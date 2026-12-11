"""Owner-only editorial operations: ideation, batch review, and staging.

Thin HTTP facade delegating business logic and state transitions to
``app.orchestrator`` (and indirectly ``app.repository``).
No X publishing endpoint. Scheduling is a draft queue without a worker.
"""
import logging
import uuid
from datetime import datetime
from typing import Literal
from uuid import UUID

import psycopg
from fastapi import APIRouter, Header, HTTPException
from pydantic import BaseModel, Field

from app import orchestrator
from app.approval_api import require_admin
from app.orchestrator import (
    BatchDecisionInput,
    ConflictError,
    DraftNotFoundError,
    IdeaNotFoundError,
    StyleViolationError,
    ValidationError,
)

router = APIRouter()
logger = logging.getLogger(__name__)


@router.get("/api/ops/ideas")
def ideas(x_admin_key: str | None = Header(default=None)):
    require_admin(x_admin_key)
    try:
        rows = orchestrator.list_editorial_ideas()
    except psycopg.Error:
        raise HTTPException(status_code=503, detail="Ideation queue unavailable")
    return {
        "ideas": [
            {
                "id": r["id"],
                "title": r["title"],
                "insight": r["core_insight"],
                "angle": r["operator_angle"],
                "evidence_status": r["evidence_status"],
                "status": r["approval_status"],
                "privacy_review_required": r["privacy_review_required"],
                "created_at": r["created_at"].isoformat(),
                "author": r["author_handle"],
                "source_url": r["post_url"],
                "generation_state": r["state"] or "not_started",
                "draft_id": str(r["draft_id"]) if r["draft_id"] else None,
            }
            for r in rows
        ],
        "automatic_generation_enabled": False,
    }


class IdeaDecision(BaseModel):
    decision: Literal["approved", "rejected", "pending"]
    evidence_status: Literal["needs_review", "verified", "rejected"] | None = None
    privacy_review_required: bool | None = None


@router.patch("/api/ops/ideas/{idea_id}")
def update_idea(
    idea_id: int,
    request: IdeaDecision,
    x_admin_key: str | None = Header(default=None),
):
    require_admin(x_admin_key)
    try:
        orchestrator.update_editorial_idea(
            idea_id,
            request.decision,
            evidence_status=request.evidence_status,
            privacy_review_required=request.privacy_review_required,
        )
    except ValidationError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    except IdeaNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except ConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    except psycopg.Error:
        raise HTTPException(status_code=503, detail="Unable to update idea")
    return {
        "id": idea_id,
        "status": request.decision,
        "draft_generated": False,
        "published": False,
    }


class BatchItem(BaseModel):
    draft_id: UUID
    version: int = Field(gt=0)
    decision: Literal["approved", "rejected"]
    evidence_reviewed: bool = False
    privacy_reviewed: bool = False
    originality_reviewed: bool = False


class BatchRequest(BaseModel):
    items: list[BatchItem] = Field(min_length=1, max_length=20)


@router.get("/api/ops/batch-diagnostics")
def batch_diagnostics(x_admin_key: str | None = Header(default=None)):
    """Read-only readiness check; no draft state changes."""
    require_admin(x_admin_key)
    try:
        return orchestrator.check_batch_schema_readiness()
    except psycopg.Error:
        raise HTTPException(status_code=503, detail="Could not inspect approval schema")


@router.post("/api/ops/batch-decisions")
def batch_decisions(
    request: BatchRequest,
    x_admin_key: str | None = Header(default=None),
):
    """All-or-nothing approval operation; actionable 409/422 for validation."""
    require_admin(x_admin_key)
    batch_items = [
        BatchDecisionInput(
            draft_id=item.draft_id,
            version=item.version,
            decision=item.decision,
            evidence_reviewed=item.evidence_reviewed,
            privacy_reviewed=item.privacy_reviewed,
            originality_reviewed=item.originality_reviewed,
        )
        for item in request.items
    ]
    try:
        results = orchestrator.apply_batch_decisions(batch_items)
    except ValidationError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    except DraftNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except StyleViolationError as exc:
        raise HTTPException(
            status_code=409,
            detail={
                "error": "Writing skill blocks approval",
                "draft_id": str(exc.draft_id),
                "issues": exc.issues,
            },
        )
    except ConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    except psycopg.UniqueViolation:
        raise HTTPException(status_code=409, detail="Draft version already decided")
    except psycopg.Error:
        logger.exception("Batch decision database error")
        raise HTTPException(
            status_code=503,
            detail="Batch approval database failed; no changes committed",
        )
    except Exception as exc:
        incident = uuid.uuid4().hex[:10]
        logger.exception("Unexpected batch decision error incident=%s", incident)
        raise HTTPException(
            status_code=500,
            detail={
                "error": "Unexpected batch approval failure",
                "incident": incident,
                "error_type": type(exc).__name__,
                "note": "No decisions committed. Check Vercel runtime logs.",
            },
        ) from None
    return {
        "results": results,
        "count": len(results),
        "published": False,
        "scheduled": False,
    }


@router.get("/api/ops/schedule")
def schedule(x_admin_key: str | None = Header(default=None)):
    require_admin(x_admin_key)
    try:
        scheduled_posts = orchestrator.list_scheduled_posts()
    except psycopg.Error:
        raise HTTPException(status_code=503, detail="Scheduling queue unavailable")
    return {"scheduled_posts": scheduled_posts, "publishing_enabled": False}


class ScheduleRequest(BaseModel):
    draft_id: UUID
    scheduled_at: datetime


@router.post("/api/ops/schedule")
def queue_approved(
    request: ScheduleRequest,
    x_admin_key: str | None = Header(default=None),
):
    """Stage a single approved original post. NO worker, NO X request."""
    require_admin(x_admin_key)
    try:
        staged = orchestrator.stage_approved_post(request.draft_id, request.scheduled_at)
    except ValidationError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    except ConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    except psycopg.Error:
        raise HTTPException(status_code=503, detail="Scheduling storage unavailable")
    return {
        "queue_id": staged["queue_id"],
        "status": staged["status"],
        "publishing_enabled": False,
        "note": "Staged only. No publishing job or X write operation exists.",
    }


@router.post("/api/ops/schedule/{queue_id}/cancel")
def cancel_queued(
    queue_id: UUID,
    x_admin_key: str | None = Header(default=None),
):
    require_admin(x_admin_key)
    try:
        return orchestrator.cancel_scheduled_post(queue_id)
    except ConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    except psycopg.Error:
        raise HTTPException(status_code=503, detail="Unable to cancel scheduled entry")
