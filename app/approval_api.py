"""Owner-only editorial review. No publishing or scheduling routes."""
import hashlib
import os
import secrets
from uuid import UUID

import psycopg
from fastapi import APIRouter, Header, HTTPException
from pydantic import BaseModel, Field

from app import orchestrator, repository
from app.orchestrator import (
    ConflictError,
    DraftNotFoundError,
    InvalidTransitionError,
    VersionConflictError,
)
from app.style_checks import check_style

router = APIRouter()


def require_admin(key: str | None):
    secret = os.getenv("X_ADMIN_KEY")
    if not secret:
        raise HTTPException(status_code=503, detail="Admin authorization not configured")
    if not key or not secrets.compare_digest(key, secret):
        raise HTTPException(status_code=403, detail="Forbidden")


def as_draft(r):
    body = r["body"]
    kind = r["kind"]
    return {
        "id": str(r["id"]),
        "version": r["version"],
        "body": body,
        "status": r["status"],
        "kind": kind,
        "source_url": r["source_url"],
        "created_at": r["created_at"].isoformat() if r["created_at"] else None,
        "title": r["title"],
        "rationale": r["rationale"],
        "factual_checks": r["factual_checks"] or [],
        "privacy_flags": r["privacy_flags"] or [],
        "evidence_status": r["evidence_status"],
        "privacy_review_required": r["privacy_review_required"],
        "human_decision": r.get("human_decision"),
        "decided_at": r["decided_at"].isoformat() if r.get("decided_at") else None,
        "character_count": len(body),
        "within_length_target": len(body) <= 280,
        "style_check": check_style(body, kind),
    }


JOINED_DRAFT = (
    "SELECT d.id, d.version, d.body, d.status, d.kind, d.source_url, d.created_at, "
    "i.title, g.rationale, g.factual_checks, g.privacy_flags, "
    "ei.evidence_status, ei.privacy_review_required, "
    "cf.human_decision, cf.decided_at "
    "FROM drafts d LEFT JOIN editorial_generations g ON g.draft_id = d.id "
    "LEFT JOIN editorial_ideas ei ON ei.id = g.editorial_idea_id "
    "LEFT JOIN ideas i ON i.id = d.idea_id "
    "LEFT JOIN critic_feedback cf ON cf.draft_id = d.id AND cf.draft_version = d.version "
)


@router.get("/api/dashboard/drafts")
def list_drafts(x_admin_key: str | None = Header(default=None)):
    require_admin(x_admin_key)
    try:
        with repository.get_connection() as conn:
            rows = conn.execute(
                JOINED_DRAFT + "ORDER BY d.created_at DESC LIMIT 50"
            ).fetchall()
    except (psycopg.Error, RuntimeError):
        raise HTTPException(
            status_code=503,
            detail="Draft review database unavailable; apply migrations 009 and 012",
        )
    return {"drafts": [as_draft(r) for r in rows], "publishing_enabled": False}


class EditRequest(BaseModel):
    version: int = Field(gt=0)
    body: str = Field(min_length=1, max_length=4000)


@router.patch("/api/dashboard/drafts/{draft_id}")
def edit_draft(
    draft_id: UUID,
    request: EditRequest,
    x_admin_key: str | None = Header(default=None),
):
    require_admin(x_admin_key)
    value = request.body.strip()
    if not value:
        raise HTTPException(status_code=422, detail="Draft text cannot be empty")
    try:
        with repository.transaction() as conn:
            row = repository.get_draft_for_update(draft_id, conn=conn)
            if not row:
                raise HTTPException(status_code=404, detail="Draft not found")
            version = row["version"]
            status = row["status"]
            old_body = row["body"]
            if status not in ("draft", "review"):
                raise HTTPException(
                    status_code=409,
                    detail="Only unapproved drafts can be edited",
                )
            if version != request.version:
                raise HTTPException(
                    status_code=409,
                    detail="Stale version; reload this draft",
                )
            if value == old_body:
                raise HTTPException(status_code=409, detail="No change to save")
            updated = repository.set_draft_body(
                draft_id,
                value,
                version + 1,
                status="review",
                expected_version=version,
                record_revision=True,
                old_body=old_body,
                old_version=version,
                conn=conn,
            )
            if not updated:
                raise HTTPException(
                    status_code=409,
                    detail="Stale version; reload this draft",
                )
            new_version = updated["version"]
    except HTTPException:
        raise
    except (psycopg.Error, RuntimeError):
        raise HTTPException(status_code=503, detail="Unable to save revision")
    return {
        "status": "review",
        "draft_id": str(draft_id),
        "version": new_version,
        "character_count": len(value),
        "within_length_target": len(value) <= 280,
        "published": False,
    }


class DecisionRequest(BaseModel):
    version: int = Field(gt=0)
    decision: str
    body: str | None = Field(default=None, max_length=4000)
    evidence_reviewed: bool = False
    privacy_reviewed: bool = False
    originality_reviewed: bool = False


@router.post("/api/dashboard/drafts/{draft_id}/decision")
def decide(
    draft_id: UUID,
    request: DecisionRequest,
    x_admin_key: str | None = Header(default=None),
):
    require_admin(x_admin_key)
    if request.decision not in ("approved", "rejected"):
        raise HTTPException(
            status_code=422, detail="Decision must be approved or rejected"
        )
    edited_body: str | None = None
    if request.body is not None:
        edited_body = request.body.strip()
        if not edited_body:
            raise HTTPException(status_code=422, detail="Draft text cannot be empty")
    try:
        with repository.transaction() as conn:
            record = repository.get_draft_for_update(draft_id, conn=conn)
            if not record:
                raise HTTPException(status_code=404, detail="Draft not found")
            version = record["version"]
            status = record["status"]
            kind = record["kind"]
            body = record["body"]

            if status in ("approved", "published"):
                raise HTTPException(
                    status_code=409,
                    detail=(
                        f"Draft is already {status} and cannot be "
                        "re-approved, re-published, or re-queued"
                    ),
                )
            if status not in ("draft", "review"):
                raise HTTPException(
                    status_code=409,
                    detail="Draft already decided or not reviewable",
                )
            if version != request.version:
                raise HTTPException(
                    status_code=409,
                    detail="Stale version; reload before deciding",
                )

            edited_in_request = edited_body is not None and edited_body != body
            final_body = edited_body if edited_in_request else body

            if request.decision == "approved":
                if kind != "post":
                    raise HTTPException(
                        status_code=409,
                        detail=(
                            "Only original standalone posts can be approved here; "
                            "replies require manual handling"
                        ),
                    )
                style_result = check_style(final_body, kind)
                if style_result["blocking"]:
                    raise HTTPException(
                        status_code=409,
                        detail={
                            "error": "Writing skill check failed",
                            "issues": style_result["blocking"],
                        },
                    )
                if not (
                    request.evidence_reviewed
                    and request.privacy_reviewed
                    and request.originality_reviewed
                ):
                    raise HTTPException(
                        status_code=422,
                        detail="Confirm evidence, privacy and originality reviews before approval",
                    )

            final_version = version
            if edited_in_request:
                updated = repository.set_draft_body(
                    draft_id,
                    final_body,
                    version + 1,
                    status="review",
                    expected_version=version,
                    record_revision=True,
                    old_body=body,
                    old_version=version,
                    conn=conn,
                )
                if not updated:
                    raise HTTPException(
                        status_code=409,
                        detail="Stale version; reload before deciding",
                    )
                final_version = updated["version"]
            elif status == "draft":
                orchestrator.transition_draft(
                    draft_id,
                    "review",
                    expected_version=version,
                    conn=conn,
                )

            digest = hashlib.sha256(final_body.encode("utf-8")).hexdigest()
            repository.record_decision(
                draft_id,
                final_version,
                digest,
                request.decision,
                reviewer="owner",
                evidence_reviewed=request.evidence_reviewed,
                privacy_reviewed=request.privacy_reviewed,
                originality_reviewed=request.originality_reviewed,
                conn=conn,
            )
            orchestrator.transition_draft(
                draft_id,
                request.decision,
                expected_version=final_version,
                conn=conn,
            )

            if request.decision == "rejected":
                human_decision = "rejected"
            elif edited_in_request or final_version > 1:
                human_decision = "edited"
            else:
                human_decision = "approved"
            repository.record_human_decision(
                draft_id,
                final_version,
                human_decision,
                conn=conn,
            )
    except HTTPException:
        raise
    except DraftNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except (VersionConflictError, InvalidTransitionError, ConflictError) as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    except psycopg.UniqueViolation:
        raise HTTPException(
            status_code=409, detail="This draft version was already decided"
        )
    except (psycopg.Error, RuntimeError):
        raise HTTPException(
            status_code=503,
            detail="Unable to record decision; apply migrations 009 and 012",
        )
    return {
        "draft_id": str(draft_id),
        "version": final_version,
        "decision": request.decision,
        "human_decision": human_decision,
        "body_sha256": digest,
        "published": False,
        "scheduled": False,
    }


@router.get("/api/dashboard/drafts/{draft_id}/history")
def history(draft_id: UUID, x_admin_key: str | None = Header(default=None)):
    require_admin(x_admin_key)
    try:
        with repository.get_connection() as conn:
            records = conn.execute(
                "SELECT version, body, recorded_at FROM draft_revisions "
                "WHERE draft_id = %s ORDER BY version DESC LIMIT 30",
                (draft_id,),
            ).fetchall()
    except (psycopg.Error, RuntimeError):
        raise HTTPException(status_code=503, detail="Revision history unavailable")
    return {
        "revisions": [
            {
                "version": r["version"],
                "body": r["body"],
                "recorded_at": r["recorded_at"].isoformat(),
            }
            for r in records
        ]
    }
