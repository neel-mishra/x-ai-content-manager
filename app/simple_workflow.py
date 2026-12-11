"""Simple, single-draft editorial workflow for the owner.

Thin HTTP facade delegating save/approve/reject transitions to
``app.orchestrator``. Save and approve use the same document version and
never publish to X.
"""
import logging
import uuid
from typing import Literal
from uuid import UUID

import psycopg
from fastapi import APIRouter, Header, HTTPException
from pydantic import BaseModel, Field

from app import orchestrator
from app.approval_api import require_admin
from app.orchestrator import (
    ConflictError,
    DraftNotFoundError,
    StyleViolationError,
    ValidationError,
    VersionConflictError,
)

router = APIRouter()
log = logging.getLogger(__name__)


class DraftAction(BaseModel):
    version: int = Field(gt=0)
    body: str = Field(min_length=1, max_length=4000)
    action: Literal["save", "approve", "reject"]
    # The owner must explicitly confirm this on the approve action.
    owner_confirmed: bool = False


@router.post("/api/workspace/drafts/{draft_id}")
def draft_action(
    draft_id: UUID,
    payload: DraftAction,
    x_admin_key: str | None = Header(default=None),
):
    require_admin(x_admin_key)
    stage = "connect"

    def _track_stage(next_stage: str) -> None:
        nonlocal stage
        stage = next_stage

    try:
        return orchestrator.execute_workspace_draft_action(
            draft_id,
            payload.version,
            payload.body,
            payload.action,
            owner_confirmed=payload.owner_confirmed,
            on_stage=_track_stage,
        )
    except ValidationError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    except DraftNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except StyleViolationError as exc:
        raise HTTPException(
            status_code=409,
            detail={"error": "Fix this draft before approval", "issues": exc.issues},
        )
    except (VersionConflictError, ConflictError) as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    except psycopg.UniqueViolation:
        raise HTTPException(
            status_code=409,
            detail="This version already has an approval decision",
        )
    except psycopg.Error as exc:
        incident = uuid.uuid4().hex[:10]
        log.exception("Studio database error incident=%s stage=%s", incident, stage)
        raise HTTPException(
            status_code=503,
            detail={
                "error": "Database operation failed. Nothing committed.",
                "stage": stage,
                "code": exc.sqlstate or "database_error",
                "incident": incident,
            },
        ) from None
    except Exception as exc:
        incident = uuid.uuid4().hex[:10]
        log.exception("Studio unexpected error incident=%s stage=%s", incident, stage)
        raise HTTPException(
            status_code=500,
            detail={
                "error": "Unexpected server error. Nothing committed.",
                "stage": stage,
                "error_type": type(exc).__name__,
                "incident": incident,
            },
        ) from None
