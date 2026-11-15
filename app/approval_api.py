"""Owner-only editorial review. No publishing or scheduling routes."""
import hashlib
import os
import secrets
from uuid import UUID

import psycopg
from fastapi import APIRouter, Header, HTTPException
from pydantic import BaseModel, Field

from app.x_oauth import _db
from app.style_checks import check_style

router = APIRouter()


def require_admin(key: str | None):
    secret = os.getenv("X_ADMIN_KEY")
    if not secret:
        raise HTTPException(status_code=503, detail="Admin authorization not configured")
    if not key or not secrets.compare_digest(key, secret):
        raise HTTPException(status_code=403, detail="Forbidden")


def as_draft(r):
    return {
        "id": str(r[0]), "version": r[1], "body": r[2],
        "status": r[3], "kind": r[4], "source_url": r[5],
        "created_at": r[6].isoformat() if r[6] else None,
        "title": r[7], "rationale": r[8],
        "factual_checks": r[9] or [], "privacy_flags": r[10] or [],
        "evidence_status": r[11], "privacy_review_required": r[12],
        "character_count": len(r[2]),
        "within_length_target": len(r[2]) <= 280,
        "style_check": check_style(r[2], r[4]),
    }


JOINED_DRAFT = (
    "SELECT d.id,d.version,d.body,d.status,d.kind,d.source_url,d.created_at,"
    "i.title,g.rationale,g.factual_checks,g.privacy_flags,"
    "ei.evidence_status,ei.privacy_review_required "
    "FROM drafts d LEFT JOIN editorial_generations g ON g.draft_id=d.id "
    "LEFT JOIN editorial_ideas ei ON ei.id=g.editorial_idea_id "
    "LEFT JOIN ideas i ON i.id=d.idea_id "
)


@router.get("/api/dashboard/drafts")
def list_drafts(x_admin_key: str | None = Header(default=None)):
    require_admin(x_admin_key)
    try:
        with _db() as conn:
            with conn.cursor() as cur:
                cur.execute(JOINED_DRAFT + "ORDER BY d.created_at DESC LIMIT 50")
                rows = cur.fetchall()
    except psycopg.Error:
        raise HTTPException(status_code=503, detail="Draft review database unavailable; apply migration 009")
    return {"drafts": [as_draft(r) for r in rows], "publishing_enabled": False}


class EditRequest(BaseModel):
    version: int = Field(gt=0)
    body: str = Field(min_length=1, max_length=4000)


@router.patch("/api/dashboard/drafts/{draft_id}")
def edit_draft(draft_id: UUID, request: EditRequest,
               x_admin_key: str | None = Header(default=None)):
    require_admin(x_admin_key)
    value = request.body.strip()
    if not value:
        raise HTTPException(status_code=422, detail="Draft text cannot be empty")
    try:
        with _db() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT version,status,body FROM drafts WHERE id=%s FOR UPDATE", (draft_id,))
                row = cur.fetchone()
                if not row:
                    raise HTTPException(status_code=404, detail="Draft not found")
                version, status, old_body = row
                if status not in ("draft", "review"):
                    raise HTTPException(status_code=409, detail="Only unapproved drafts can be edited")
                if version != request.version:
                    raise HTTPException(status_code=409, detail="Stale version; reload this draft")
                if value == old_body:
                    raise HTTPException(status_code=409, detail="No change to save")
                cur.execute(
                    "INSERT INTO draft_revisions (draft_id,version,body) VALUES (%s,%s,%s)"
                    " ON CONFLICT DO NOTHING", (draft_id,version,old_body)
                )
                cur.execute(
                    "UPDATE drafts SET version=version+1,body=%s,status='review' WHERE id=%s "
                    "RETURNING version", (value,draft_id)
                )
                new_version = cur.fetchone()[0]
                cur.execute(
                    "INSERT INTO draft_revisions (draft_id,version,body) "
                    "VALUES (%s,%s,%s)", (draft_id,new_version,value)
                )
    except psycopg.Error:
        raise HTTPException(status_code=503, detail="Unable to save revision")
    return {
        "status": "review", "draft_id": str(draft_id), "version": new_version,
        "character_count": len(value), "within_length_target": len(value) <= 280,
        "published": False,
    }


class DecisionRequest(BaseModel):
    version: int = Field(gt=0)
    decision: str
    evidence_reviewed: bool = False
    privacy_reviewed: bool = False
    originality_reviewed: bool = False


@router.post("/api/dashboard/drafts/{draft_id}/decision")
def decide(draft_id: UUID, request: DecisionRequest,
           x_admin_key: str | None = Header(default=None)):
    require_admin(x_admin_key)
    if request.decision not in ("approved", "rejected"):
        raise HTTPException(status_code=422, detail="Decision must be approved or rejected")
    try:
        with _db() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT version,status,kind,body FROM drafts WHERE id=%s FOR UPDATE",
                    (draft_id,),
                )
                record = cur.fetchone()
                if not record:
                    raise HTTPException(status_code=404, detail="Draft not found")
                version, status, kind, body = record
                if status not in ("draft", "review"):
                    raise HTTPException(status_code=409, detail="Draft already decided or not reviewable")
                if version != request.version:
                    raise HTTPException(status_code=409, detail="Stale version; reload before deciding")
                if request.decision == "approved":
                    if kind != "post":
                        raise HTTPException(
                            status_code=409,
                            detail="Only original standalone posts can be approved here; replies require manual handling",
                        )
                    style_result = check_style(body, kind)
                    if style_result["blocking"]:
                        raise HTTPException(
                            status_code=409,
                            detail={"error": "Writing skill check failed",
                                    "issues": style_result["blocking"]},
                        )
                    if not (request.evidence_reviewed and request.privacy_reviewed
                            and request.originality_reviewed):
                        raise HTTPException(
                            status_code=422,
                            detail="Confirm evidence, privacy and originality reviews before approval",
                        )
                digest = hashlib.sha256(body.encode("utf-8")).hexdigest()
                cur.execute(
                    "INSERT INTO approvals "
                    "(draft_id,draft_version,body_sha256,decision,reviewer,"
                    "evidence_reviewed,privacy_reviewed,originality_reviewed) "
                    "VALUES (%s,%s,%s,%s,'owner',%s,%s,%s)",
                    (draft_id,version,digest,request.decision,
                     request.evidence_reviewed,request.privacy_reviewed,
                     request.originality_reviewed),
                )
                cur.execute(
                    "UPDATE drafts SET status=%s WHERE id=%s",
                    (request.decision,draft_id),
                )
    except psycopg.UniqueViolation:
        raise HTTPException(status_code=409, detail="This draft version was already decided")
    except psycopg.Error:
        raise HTTPException(status_code=503, detail="Unable to record decision; apply migration 009")
    return {
        "draft_id": str(draft_id), "version": version, "decision": request.decision,
        "body_sha256": digest, "published": False, "scheduled": False,
    }


@router.get("/api/dashboard/drafts/{draft_id}/history")
def history(draft_id: UUID, x_admin_key: str | None = Header(default=None)):
    require_admin(x_admin_key)
    try:
        with _db() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT version,body,recorded_at FROM draft_revisions "
                    "WHERE draft_id=%s ORDER BY version DESC LIMIT 30", (draft_id,)
                )
                records = cur.fetchall()
    except psycopg.Error:
        raise HTTPException(status_code=503, detail="Revision history unavailable")
    return {"revisions": [
        {"version": r[0], "body": r[1], "recorded_at": r[2].isoformat()}
        for r in records
    ]}
