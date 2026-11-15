"""Simple, single-draft editorial workflow for the owner.

Save and approve use the same document version and never publish to X.
"""
import hashlib
import logging
from typing import Literal
from uuid import UUID

import psycopg
from fastapi import APIRouter, Header, HTTPException
from pydantic import BaseModel, Field

from app.approval_api import require_admin
from app.style_checks import check_style
from app.x_oauth import _db

router = APIRouter()
log = logging.getLogger(__name__)


class DraftAction(BaseModel):
    version: int = Field(gt=0)
    body: str = Field(min_length=1, max_length=4000)
    action: Literal["save", "approve", "reject"]
    # The owner must explicitly confirm this on the approve action.
    owner_confirmed: bool = False


@router.post("/api/workspace/drafts/{draft_id}")
def draft_action(draft_id: UUID, payload: DraftAction,
                 x_admin_key: str | None = Header(default=None)):
    require_admin(x_admin_key)
    text = payload.body.strip()
    if not text:
        raise HTTPException(status_code=422, detail="Post text cannot be empty")
    if payload.action == "approve":
        if not payload.owner_confirmed:
            raise HTTPException(status_code=422, detail="Confirm that you reviewed facts, originality, and privacy")
        blocks = check_style(text, "post")["blocking"]
        if blocks:
            raise HTTPException(status_code=409, detail={"error": "Fix this draft before approval", "issues": blocks})
    try:
        with _db() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT version,status,kind,body FROM drafts WHERE id=%s FOR UPDATE",
                    (draft_id,)
                )
                record = cur.fetchone()
                if not record:
                    raise HTTPException(status_code=404, detail="Draft not found")
                version, status, kind, original = record
                if version != payload.version:
                    raise HTTPException(status_code=409, detail="This draft changed in another tab. Reload and try again.")
                if status not in ("draft", "review"):
                    raise HTTPException(status_code=409, detail="This draft is no longer editable.")
                if payload.action == "approve" and kind != "post":
                    raise HTTPException(status_code=409, detail="Only standalone original posts can be approved here.")

                changed = text != original
                new_version = version + int(changed)

                if changed:
                    # Snapshot pre-edit text and new version in the same transaction.
                    cur.execute(
                        "INSERT INTO draft_revisions (draft_id,version,body) "
                        "VALUES (%s,%s,%s) ON CONFLICT DO NOTHING",
                        (draft_id, version, original)
                    )
                    cur.execute(
                        "UPDATE drafts SET body=%s,version=%s,status='review' WHERE id=%s",
                        (text, new_version, draft_id)
                    )
                    cur.execute(
                        "INSERT INTO draft_revisions (draft_id,version,body) "
                        "VALUES (%s,%s,%s) ON CONFLICT DO NOTHING",
                        (draft_id, new_version, text)
                    )

                if payload.action in ("approve", "reject"):
                    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
                    approved = payload.action == "approve"
                    cur.execute(
                        "INSERT INTO approvals "
                        "(draft_id,draft_version,body_sha256,decision,reviewer,"
                        "evidence_reviewed,privacy_reviewed,originality_reviewed) "
                        "VALUES (%s,%s,%s,%s,'owner',%s,%s,%s)",
                        (draft_id,new_version,digest,
                         "approved" if approved else "rejected",
                         approved,approved,approved)
                    )
                    cur.execute(
                        "UPDATE drafts SET status=%s WHERE id=%s",
                        ("approved" if approved else "rejected",draft_id)
                    )
                final_status = (
                    "approved" if payload.action == "approve"
                    else "rejected" if payload.action == "reject"
                    else "review"
                )
    except HTTPException:
        raise
    except psycopg.UniqueViolation:
        raise HTTPException(status_code=409, detail="This version already has an approval decision")
    except psycopg.Error as exc:
        log.exception("Single draft action failed for %s", draft_id)
        raise HTTPException(status_code=503, detail={
            "error": "Could not save to Neon",
            "code": exc.sqlstate or "database_error",
            "hint": "Nothing changed. Check the database migration 009 and server logs."
        })

    return {
        "draft_id": str(draft_id), "status": final_status,
        "version": new_version, "saved": True, "published": False,
        "character_count": len(text), "changed": changed,
    }
