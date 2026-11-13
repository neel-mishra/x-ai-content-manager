"""Read-only admin view for editorial candidates. No auto publishing."""
import os
import secrets

import psycopg
from fastapi import APIRouter, Header, HTTPException
from app.x_oauth import _db

router = APIRouter()

@router.get("/api/editorial/ideas")
def list_editorial_ideas(x_admin_key: str | None = Header(default=None)):
    key = os.getenv("X_ADMIN_KEY")
    if not key:
        raise HTTPException(status_code=503, detail="Editorial endpoint not configured")
    if not x_admin_key or not secrets.compare_digest(x_admin_key, key):
        raise HTTPException(status_code=403, detail="Forbidden")
    try:
        with _db() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT i.id,i.title,i.core_insight,i.operator_angle,"
                    "i.evidence_status,i.approval_status,i.privacy_review_required,"
                    "p.author_handle,p.post_url "
                    "FROM editorial_ideas i JOIN source_posts p "
                    "ON p.x_post_id=i.source_post_id "
                    "ORDER BY i.created_at DESC, i.id DESC LIMIT 25"
                )
                rows = cur.fetchall()
    except psycopg.Error:
        raise HTTPException(status_code=503, detail="Editorial queue unavailable; apply migration 004")
    ideas = [
        dict(id=r[0], title=r[1], core_insight=r[2], operator_angle=r[3],
             evidence_status=r[4], approval_status=r[5],
             privacy_review_required=r[6], author_handle=r[7], source_url=r[8])
        for r in rows
    ]
    return {"status":"ok","count":len(ideas),"ideas":ideas,
            "note":"Internal review only. No drafts approved or posts published."}
