"""Owner-only editorial operations: ideation, batch review, and staging.

No X publishing endpoint. Scheduling is a draft queue without a worker.
"""
import hashlib
import logging
import uuid
from datetime import datetime, timezone
from typing import Literal
from uuid import UUID

import psycopg
from fastapi import APIRouter, Header, HTTPException
from pydantic import BaseModel, Field

from app.x_oauth import _db
from app.approval_api import require_admin
from app.style_checks import check_style

router = APIRouter()
logger = logging.getLogger(__name__)


@router.get("/api/ops/ideas")
def ideas(x_admin_key: str | None = Header(default=None)):
    require_admin(x_admin_key)
    try:
        with _db() as conn:
            rows = conn.execute(
                "SELECT i.id,i.title,i.core_insight,i.operator_angle,i.evidence_status,"
                "i.approval_status,i.privacy_review_required,i.created_at,"
                "p.author_handle,p.post_url,g.state,g.draft_id "
                "FROM editorial_ideas i JOIN source_posts p ON p.x_post_id=i.source_post_id "
                "LEFT JOIN editorial_generations g ON g.editorial_idea_id=i.id "
                "ORDER BY i.created_at DESC,i.id DESC LIMIT 100"
            ).fetchall()
    except psycopg.Error:
        raise HTTPException(status_code=503, detail="Ideation queue unavailable")
    return {"ideas": [
        {"id":r[0],"title":r[1],"insight":r[2],"angle":r[3],
         "evidence_status":r[4],"status":r[5],"privacy_review_required":r[6],
         "created_at":r[7].isoformat(),"author":r[8],"source_url":r[9],
         "generation_state":r[10] or "not_started",
         "draft_id":str(r[11]) if r[11] else None}
        for r in rows
    ],"automatic_generation_enabled":False}


class IdeaDecision(BaseModel):
    decision: Literal["approved","rejected","pending"]
    evidence_status: Literal["needs_review","verified","rejected"] | None = None
    privacy_review_required: bool | None = None


@router.patch("/api/ops/ideas/{idea_id}")
def update_idea(idea_id: int, request: IdeaDecision,
                x_admin_key: str | None = Header(default=None)):
    require_admin(x_admin_key)
    if idea_id < 1:
        raise HTTPException(status_code=422, detail="Invalid idea")
    if request.decision == "approved" and request.evidence_status == "rejected":
        raise HTTPException(status_code=422, detail="Rejected evidence cannot be approved")
    try:
        with _db() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT evidence_status FROM editorial_ideas WHERE id=%s FOR UPDATE", (idea_id,))
                existing = cur.fetchone()
                if not existing:
                    raise HTTPException(status_code=404, detail="Idea not found")
                if request.decision == "approved" and (request.evidence_status or existing[0]) == "rejected":
                    raise HTTPException(status_code=409, detail="Rejected evidence cannot be prioritized")
                cur.execute(
                    "UPDATE editorial_ideas SET approval_status=%s,"
                    "evidence_status=COALESCE(%s,evidence_status),"
                    "privacy_review_required=COALESCE(%s,privacy_review_required) "
                    "WHERE id=%s RETURNING id",
                    (request.decision,request.evidence_status,
                     request.privacy_review_required,idea_id),
                )
                if not cur.fetchone():
                    raise HTTPException(status_code=404, detail="Idea not found")
    except psycopg.Error:
        raise HTTPException(status_code=503, detail="Unable to update idea")
    return {"id":idea_id,"status":request.decision,"draft_generated":False,
            "published":False}


class BatchItem(BaseModel):
    draft_id: UUID
    version: int = Field(gt=0)
    decision: Literal["approved","rejected"]
    evidence_reviewed: bool = False
    privacy_reviewed: bool = False
    originality_reviewed: bool = False


class BatchRequest(BaseModel):
    items: list[BatchItem] = Field(min_length=1,max_length=20)


@router.get("/api/ops/batch-diagnostics")
def batch_diagnostics(x_admin_key: str | None = Header(default=None)):
    """Read-only readiness check; no draft state changes."""
    require_admin(x_admin_key)
    required = {
        "drafts": {"id", "version", "body", "kind", "status"},
        "approvals": {"draft_id", "draft_version", "body_sha256",
                      "decision", "reviewer", "evidence_reviewed",
                      "privacy_reviewed", "originality_reviewed"},
    }
    try:
        with _db() as conn:
            rows = conn.execute(
                "SELECT table_name,column_name FROM information_schema.columns "
                "WHERE table_schema='public' AND table_name IN ('drafts','approvals')"
            ).fetchall()
    except psycopg.Error:
        raise HTTPException(status_code=503, detail="Could not inspect approval schema")
    present = {}
    for table, column in rows:
        present.setdefault(table, set()).add(column)
    missing = {
        table: sorted(columns - present.get(table, set()))
        for table, columns in required.items()
    }
    return {"schema_ready": not any(missing.values()), "missing_columns": missing,
            "note": "Read-only. No decisions made."}


@router.post("/api/ops/batch-decisions")
def batch_decisions(request: BatchRequest,
                    x_admin_key: str | None = Header(default=None)):
    """All-or-nothing approval operation; actionable 409/422 for validation."""
    require_admin(x_admin_key)
    if len({item.draft_id for item in request.items}) != len(request.items):
        raise HTTPException(status_code=422, detail="Duplicate draft in batch")
    items = sorted(request.items, key=lambda item: str(item.draft_id))
    results = []
    try:
        with _db() as conn:
            with conn.cursor() as cur:
                # Validate every item before any inserts, with row locks held throughout.
                validated = []
                for item in items:
                    cur.execute(
                        "SELECT version,status,kind,body FROM drafts WHERE id=%s FOR UPDATE",
                        (item.draft_id,)
                    )
                    row = cur.fetchone()
                    if not row:
                        raise HTTPException(status_code=404, detail="Draft not found")
                    version, status, kind, body = row
                    if status not in ("draft", "review") or version != item.version:
                        raise HTTPException(status_code=409, detail="Stale or decided draft in batch")
                    if item.decision == "approved":
                        if kind != "post":
                            raise HTTPException(
                                status_code=409,
                                detail="Only original standalone posts may be approved",
                            )
                        if not (item.evidence_reviewed and item.privacy_reviewed
                                and item.originality_reviewed):
                            raise HTTPException(
                                status_code=422,
                                detail="Every approval needs three explicit attestations",
                            )
                        failures = check_style(body, kind)["blocking"]
                        if failures:
                            raise HTTPException(
                                status_code=409,
                                detail={"error": "Writing skill blocks approval",
                                        "draft_id": str(item.draft_id),
                                        "issues": failures},
                            )
                    validated.append((item, version, body))

                for item, version, body in validated:
                    digest = hashlib.sha256(body.encode("utf-8")).hexdigest()
                    cur.execute(
                        "INSERT INTO approvals (draft_id,draft_version,body_sha256,"
                        "decision,reviewer,evidence_reviewed,privacy_reviewed,originality_reviewed) "
                        "VALUES (%s,%s,%s,%s,'owner',%s,%s,%s)",
                        (item.draft_id, version, digest, item.decision,
                         item.evidence_reviewed, item.privacy_reviewed,
                         item.originality_reviewed),
                    )
                    cur.execute(
                        "UPDATE drafts SET status=%s WHERE id=%s",
                        (item.decision, item.draft_id),
                    )
                    results.append({
                        "draft_id": str(item.draft_id), "version": version,
                        "decision": item.decision,
                    })
    except HTTPException:
        raise
    except psycopg.UniqueViolation:
        raise HTTPException(status_code=409, detail="Draft version already decided")
    except psycopg.Error:
        logger.exception("Batch decision database error")
        raise HTTPException(status_code=503, detail="Batch approval database failed; no changes committed")
    except Exception as exc:
        incident = uuid.uuid4().hex[:10]
        logger.exception("Unexpected batch decision error incident=%s", incident)
        raise HTTPException(
            status_code=500,
            detail={"error": "Unexpected batch approval failure",
                    "incident": incident,
                    "error_type": type(exc).__name__,
                    "note": "No decisions committed. Check Vercel runtime logs."},
        ) from None
    return {"results": results, "count": len(results), "published": False,
            "scheduled": False}


@router.get("/api/ops/schedule")
def schedule(x_admin_key: str | None = Header(default=None)):
    require_admin(x_admin_key)
    try:
        with _db() as conn:
            rows=conn.execute(
                "SELECT s.id,s.scheduled_at,s.status,d.id,d.body,d.version,"
                "a.draft_version,a.body_sha256 "
                "FROM scheduled_posts s JOIN approvals a ON s.approval_id=a.id "
                "JOIN drafts d ON d.id=a.draft_id "
                "ORDER BY s.scheduled_at ASC LIMIT 100"
            ).fetchall()
    except psycopg.Error:
        raise HTTPException(status_code=503, detail="Scheduling queue unavailable")
    return {"scheduled_posts":[
        {"id":str(r[0]),"scheduled_at":r[1].isoformat(),"status":r[2],
         "draft_id":str(r[3]),"body":r[4],"current_version":r[5],
         "approved_version":r[6],
         "approved_text_matches":r[5]==r[6] and hashlib.sha256(r[4].encode()).hexdigest()==r[7]}
        for r in rows],"publishing_enabled":False}


class ScheduleRequest(BaseModel):
    draft_id: UUID
    scheduled_at: datetime


@router.post("/api/ops/schedule")
def queue_approved(request: ScheduleRequest,
                   x_admin_key: str | None = Header(default=None)):
    """Stage a single approved original post. NO worker, NO X request."""
    require_admin(x_admin_key)
    when=request.scheduled_at
    if when.tzinfo is None or when.utcoffset() is None:
        raise HTTPException(status_code=422, detail="Specify a timezone offset")
    if when.astimezone(timezone.utc) <= datetime.now(timezone.utc):
        raise HTTPException(status_code=422, detail="Schedule must be in the future")
    try:
        with _db() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT d.kind,d.status,d.version,d.body,"
                    "a.id,a.draft_version,a.body_sha256,"
                    "a.evidence_reviewed,a.privacy_reviewed,a.originality_reviewed "
                    "FROM drafts d JOIN approvals a ON a.draft_id=d.id "
                    "AND a.decision='approved' WHERE d.id=%s FOR UPDATE OF d",
                    (request.draft_id,)
                )
                row=cur.fetchone()
                if not row:
                    raise HTTPException(status_code=409, detail="No approval recorded for draft")
                kind,status,version,body,approval_id,approved_version,digest,evidence,privacy,originality=row
                if kind!="post" or status!="approved":
                    raise HTTPException(status_code=409, detail="Only approved original posts can be staged")
                if version!=approved_version or hashlib.sha256(body.encode()).hexdigest()!=digest:
                    raise HTTPException(status_code=409, detail="Approved content changed")
                if not (evidence and privacy and originality):
                    raise HTTPException(status_code=409, detail="Missing approval attestations")
                if check_style(body,"post")["blocking"]:
                    raise HTTPException(status_code=409, detail="Current voice rules block this post")
                cur.execute(
                    "INSERT INTO scheduled_posts (approval_id,scheduled_at,status) "
                    "VALUES (%s,%s,'queued') "
                    "ON CONFLICT (approval_id) DO UPDATE SET "
                    "scheduled_at=EXCLUDED.scheduled_at,status='queued',last_error=NULL "
                    "WHERE scheduled_posts.status='cancelled' RETURNING id",
                    (approval_id,when)
                )
                result=cur.fetchone()
                if not result:
                    raise HTTPException(status_code=409, detail="Post already staged in an active queue entry")
                queue_id=result[0]
                cur.execute("UPDATE drafts SET status='scheduled' WHERE id=%s",(request.draft_id,))
    except psycopg.Error:
        raise HTTPException(status_code=503,detail="Scheduling storage unavailable")
    return {"queue_id":str(queue_id),"status":"queued","publishing_enabled":False,
            "note":"Staged only. No publishing job or X write operation exists."}


@router.post("/api/ops/schedule/{queue_id}/cancel")
def cancel_queued(queue_id: UUID,x_admin_key: str | None = Header(default=None)):
    require_admin(x_admin_key)
    try:
        with _db() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "UPDATE scheduled_posts SET status='cancelled' WHERE id=%s AND status='queued' "
                    "RETURNING approval_id",(queue_id,)
                )
                result=cur.fetchone()
                if not result:
                    raise HTTPException(status_code=409,detail="Only queued entries can be cancelled")
                cur.execute(
                    "UPDATE drafts SET status='approved' WHERE id=("
                    "SELECT draft_id FROM approvals WHERE id=%s) AND status='scheduled'",
                    (result[0],)
                )
    except psycopg.Error:
        raise HTTPException(status_code=503,detail="Unable to cancel scheduled entry")
    return {"status":"cancelled","published":False}
