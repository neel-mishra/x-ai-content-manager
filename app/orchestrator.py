"""Pipeline coordination and canonical draft state machine.

Canonical state-machine mapping (mission terms -> Postgres schema/enum):
    - ``idea`` -> row in ``editorial_ideas`` / ``ideas`` (not a ``drafts.status`` state)
    - ``drafting`` -> ``draft``
    - ``needs_review`` -> ``review``
    - ``approved`` -> ``approved``
    - ``published`` -> ``published``
    - ``failed`` -> ``failed``
    - plus existing enum values ``rejected`` and ``scheduled``

Postgres ``drafts.status`` enum values:
    ``draft | review | approved | rejected | scheduled | published | failed``

Allowed transitions:
    - ``draft`` -> ``review``
    - ``review`` -> ``approved`` | ``rejected``
    - ``approved`` -> ``scheduled`` | ``published``
    - ``scheduled`` -> ``published`` | ``failed`` | ``approved`` (cancellation restores ``approved``)
    - ``published`` -> (terminal; no outgoing transitions)
    - ``failed`` -> (terminal; no outgoing transitions)
    - ``rejected`` -> (terminal; no outgoing transitions)

No FastAPI or HTTP concerns belong in this module.
"""
from __future__ import annotations

import hashlib
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any
from uuid import UUID

import psycopg

from app import repository
from app.style_checks import check_style

VALID_DRAFT_STATES: frozenset[str] = frozenset({
    "draft",
    "review",
    "approved",
    "rejected",
    "scheduled",
    "published",
    "failed",
})

TERMINAL_STATES: frozenset[str] = frozenset({
    "published",
    "failed",
    "rejected",
})

ALLOWED_TRANSITIONS: dict[str, frozenset[str]] = {
    "draft": frozenset({"review"}),
    "review": frozenset({"approved", "rejected"}),
    "approved": frozenset({"scheduled", "published"}),
    "scheduled": frozenset({"published", "failed", "approved"}),
    "published": frozenset(),
    "failed": frozenset(),
    "rejected": frozenset(),
}

MISSION_STATE_MAP: dict[str, str] = {
    "idea": "editorial_ideas/ideas row (not a draft state)",
    "drafting": "draft",
    "needs_review": "review",
    "approved": "approved",
    "rejected": "rejected",
    "scheduled": "scheduled",
    "published": "published",
    "failed": "failed",
}


class OrchestratorError(Exception):
    """Base domain error raised by the orchestrator."""


class DraftNotFoundError(OrchestratorError):
    """Raised when a target draft does not exist."""


class IdeaNotFoundError(OrchestratorError):
    """Raised when a target editorial idea does not exist."""


class ValidationError(OrchestratorError):
    """Raised when domain input validation fails."""


class ConflictError(OrchestratorError):
    """Raised when current state conflicts with the requested action."""


class VersionConflictError(ConflictError):
    """Raised when an expected draft version does not match the database."""


class InvalidTransitionError(ConflictError):
    """Raised when a draft transition violates ALLOWED_TRANSITIONS."""


class StyleViolationError(ConflictError):
    """Raised when neel-voice mechanical style rules block an action."""

    def __init__(self, message: str, issues: list[str], draft_id: UUID | None = None):
        super().__init__(message)
        self.issues = issues
        self.draft_id = draft_id


def can_transition(from_state: str, to_state: str) -> bool:
    """Return True iff ``from_state -> to_state`` is allowed by the state machine."""
    if from_state not in VALID_DRAFT_STATES or to_state not in VALID_DRAFT_STATES:
        return False
    return to_state in ALLOWED_TRANSITIONS.get(from_state, frozenset())


def transition_draft(
    draft_id: UUID,
    to_state: str,
    expected_version: int | None = None,
    *,
    conn: psycopg.Connection | None = None,
) -> dict[str, Any]:
    """Validate and atomically apply a guarded draft state transition.

    Raises ``DraftNotFoundError``, ``VersionConflictError``, or
    ``InvalidTransitionError`` instead of performing a silent no-op.
    """
    if to_state not in VALID_DRAFT_STATES:
        raise InvalidTransitionError(f"Unknown target draft state: {to_state!r}")

    with repository.transaction(conn) as tx_conn:
        draft = repository.get_draft_for_update(draft_id, conn=tx_conn)
        if not draft:
            raise DraftNotFoundError(f"Draft {draft_id} not found")

        current_state = draft["status"]
        current_version = draft["version"]

        if expected_version is not None and current_version != expected_version:
            raise VersionConflictError(
                f"Version conflict for draft {draft_id}: expected {expected_version}, got {current_version}"
            )

        if not can_transition(current_state, to_state):
            raise InvalidTransitionError(
                f"Illegal draft state transition: {current_state!r} -> {to_state!r}"
            )

        updated = repository.transition_draft(
            draft_id,
            to_state,
            from_states=(current_state,),
            expected_version=expected_version,
            conn=tx_conn,
        )
        if not updated:
            raise ConflictError(f"Draft {draft_id} changed concurrently during transition")

    return {
        "draft_id": updated["id"],
        "status": updated["status"],
        "version": updated["version"],
        "previous_status": current_state,
    }


def _promote_draft_to_review_if_needed(
    draft: dict[str, Any],
    *,
    conn: psycopg.Connection,
) -> None:
    """Advance a 'draft' row into 'review' before applying a review decision."""
    if draft["status"] == "draft":
        transition_draft(
            draft["id"],
            "review",
            expected_version=draft["version"],
            conn=conn,
        )


# ---------------------------------------------------------------------------
# Editorial operations coordination
# ---------------------------------------------------------------------------

def list_editorial_ideas(limit: int = 100) -> list[dict[str, Any]]:
    return repository.list_editorial_ideas(limit=limit)


def update_editorial_idea(
    idea_id: int,
    decision: str,
    evidence_status: str | None = None,
    privacy_review_required: bool | None = None,
) -> dict[str, Any]:
    if idea_id < 1:
        raise ValidationError("Invalid idea")
    if decision == "approved" and evidence_status == "rejected":
        raise ValidationError("Rejected evidence cannot be approved")

    with repository.transaction() as conn:
        existing = repository.get_editorial_idea_for_update(idea_id, conn=conn)
        if not existing:
            raise IdeaNotFoundError("Idea not found")
        effective_evidence = evidence_status or existing["evidence_status"]
        if decision == "approved" and effective_evidence == "rejected":
            raise ConflictError("Rejected evidence cannot be prioritized")
        updated = repository.update_editorial_idea(
            idea_id,
            decision,
            evidence_status=evidence_status,
            privacy_review_required=privacy_review_required,
            conn=conn,
        )
        if not updated:
            raise IdeaNotFoundError("Idea not found")
    return updated


def check_batch_schema_readiness() -> dict[str, Any]:
    required = {
        "drafts": {"id", "version", "body", "kind", "status"},
        "approvals": {
            "draft_id",
            "draft_version",
            "body_sha256",
            "decision",
            "reviewer",
            "evidence_reviewed",
            "privacy_reviewed",
            "originality_reviewed",
        },
    }
    present = repository.get_schema_columns(tuple(required.keys()))
    missing = {
        table: sorted(columns - present.get(table, set()))
        for table, columns in required.items()
    }
    return {
        "schema_ready": not any(missing.values()),
        "missing_columns": missing,
        "note": "Read-only. No decisions made.",
    }


@dataclass(frozen=True)
class BatchDecisionInput:
    draft_id: UUID
    version: int
    decision: str
    evidence_reviewed: bool = False
    privacy_reviewed: bool = False
    originality_reviewed: bool = False


def apply_batch_decisions(items: Sequence[BatchDecisionInput]) -> list[dict[str, Any]]:
    """Validate and apply all batch approval/rejection decisions in one transaction."""
    if len({item.draft_id for item in items}) != len(items):
        raise ValidationError("Duplicate draft in batch")

    ordered = sorted(items, key=lambda item: str(item.draft_id))
    results: list[dict[str, Any]] = []

    with repository.transaction() as conn:
        validated: list[tuple[BatchDecisionInput, dict[str, Any]]] = []
        for item in ordered:
            row = repository.get_draft_for_update(item.draft_id, conn=conn)
            if not row:
                raise DraftNotFoundError("Draft not found")
            if row["status"] not in ("draft", "review") or row["version"] != item.version:
                raise ConflictError("Stale or decided draft in batch")
            if item.decision == "approved":
                if row["kind"] != "post":
                    raise ConflictError("Only original standalone posts may be approved")
                if not (
                    item.evidence_reviewed
                    and item.privacy_reviewed
                    and item.originality_reviewed
                ):
                    raise ValidationError("Every approval needs three explicit attestations")
                failures = check_style(row["body"], row["kind"])["blocking"]
                if failures:
                    raise StyleViolationError(
                        "Writing skill blocks approval",
                        issues=failures,
                        draft_id=item.draft_id,
                    )
            validated.append((item, row))

        for item, row in validated:
            version = row["version"]
            body = row["body"]
            digest = hashlib.sha256(body.encode("utf-8")).hexdigest()
            _promote_draft_to_review_if_needed(row, conn=conn)
            repository.record_decision(
                item.draft_id,
                version,
                digest,
                item.decision,
                reviewer="owner",
                evidence_reviewed=item.evidence_reviewed,
                privacy_reviewed=item.privacy_reviewed,
                originality_reviewed=item.originality_reviewed,
                conn=conn,
            )
            transition_draft(
                item.draft_id,
                item.decision,
                expected_version=version,
                conn=conn,
            )
            results.append({
                "draft_id": str(item.draft_id),
                "version": version,
                "decision": item.decision,
            })

    return results


def list_scheduled_posts(limit: int = 100) -> list[dict[str, Any]]:
    rows = repository.list_scheduled_posts(limit=limit)
    return [
        {
            "id": str(r["queue_id"]),
            "scheduled_at": r["scheduled_at"].isoformat(),
            "status": r["queue_status"],
            "draft_id": str(r["draft_id"]),
            "body": r["body"],
            "current_version": r["current_version"],
            "approved_version": r["approved_version"],
            "approved_text_matches": (
                r["current_version"] == r["approved_version"]
                and hashlib.sha256(r["body"].encode()).hexdigest() == r["body_sha256"]
            ),
        }
        for r in rows
    ]


def stage_approved_post(draft_id: UUID, scheduled_at: datetime) -> dict[str, Any]:
    """Validate and stage an approved standalone post into the schedule queue."""
    if scheduled_at.tzinfo is None or scheduled_at.utcoffset() is None:
        raise ValidationError("Specify a timezone offset")
    if scheduled_at.astimezone(timezone.utc) <= datetime.now(timezone.utc):
        raise ValidationError("Schedule must be in the future")

    with repository.transaction() as conn:
        row = repository.get_approved_draft_for_scheduling(draft_id, conn=conn)
        if not row:
            raise ConflictError("No approval recorded for draft")
        if row["kind"] != "post" or row["status"] != "approved":
            raise ConflictError("Only approved original posts can be staged")
        if (
            row["version"] != row["approved_version"]
            or hashlib.sha256(row["body"].encode()).hexdigest() != row["body_sha256"]
        ):
            raise ConflictError("Approved content changed")
        if not (
            row["evidence_reviewed"]
            and row["privacy_reviewed"]
            and row["originality_reviewed"]
        ):
            raise ConflictError("Missing approval attestations")
        if check_style(row["body"], "post")["blocking"]:
            raise ConflictError("Current voice rules block this post")

        queued = repository.upsert_scheduled_post(
            row["approval_id"], scheduled_at, conn=conn
        )
        if not queued:
            raise ConflictError("Post already staged in an active queue entry")

        transition_draft(
            draft_id,
            "scheduled",
            expected_version=row["version"],
            conn=conn,
        )

    return {"queue_id": str(queued["id"]), "status": "queued"}


def cancel_scheduled_post(queue_id: UUID) -> dict[str, Any]:
    """Cancel a queued schedule entry and restore its draft to approved."""
    with repository.transaction() as conn:
        cancelled = repository.cancel_scheduled_post(queue_id, conn=conn)
        if not cancelled:
            raise ConflictError("Only queued entries can be cancelled")

        draft = repository.get_draft_for_update(cancelled["draft_id"], conn=conn)
        if draft and draft["status"] == "scheduled":
            transition_draft(
                cancelled["draft_id"],
                "approved",
                expected_version=draft["version"],
                conn=conn,
            )

    return {"status": "cancelled", "published": False}


# ---------------------------------------------------------------------------
# Simple single-draft workspace coordination
# ---------------------------------------------------------------------------

def execute_workspace_draft_action(
    draft_id: UUID,
    version: int,
    body: str,
    action: str,
    *,
    owner_confirmed: bool = False,
    on_stage: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """Coordinate save, approve, or reject for a single draft in Content Studio."""
    def _set_stage(stage: str) -> None:
        if on_stage is not None:
            on_stage(stage)

    text = body.strip()
    if not text:
        raise ValidationError("Post text cannot be empty")
    if action == "approve":
        if not owner_confirmed:
            raise ValidationError("Confirm that you reviewed facts, originality, and privacy")
        blocks = check_style(text, "post")["blocking"]
        if blocks:
            raise StyleViolationError("Fix this draft before approval", issues=blocks)

    with repository.transaction() as conn:
        _set_stage("read_draft")
        record = repository.get_draft_for_update(draft_id, conn=conn)
        if not record:
            raise DraftNotFoundError("Draft not found")
        if record["version"] != version:
            raise VersionConflictError(
                "This draft changed in another tab. Reload and try again."
            )
        if record["status"] not in ("draft", "review"):
            raise ConflictError("This draft is no longer editable.")
        if action == "approve" and record["kind"] != "post":
            raise ConflictError("Only standalone original posts can be approved here.")

        changed = text != record["body"]
        new_version = record["version"] + int(changed)

        if changed:
            _set_stage("save_draft")
            repository.set_draft_body(
                draft_id,
                text,
                new_version,
                status="review",
                expected_version=record["version"],
                conn=conn,
            )
        elif record["status"] == "draft":
            transition_draft(
                draft_id,
                "review",
                expected_version=new_version,
                conn=conn,
            )

        if action in ("approve", "reject"):
            digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
            approved = action == "approve"
            decision = "approved" if approved else "rejected"
            _set_stage("record_approval")
            repository.record_decision(
                draft_id,
                new_version,
                digest,
                decision,
                reviewer="owner",
                evidence_reviewed=approved,
                privacy_reviewed=approved,
                originality_reviewed=approved,
                conn=conn,
            )
            _set_stage("set_status")
            transitioned = transition_draft(
                draft_id,
                decision,
                expected_version=new_version,
                conn=conn,
            )
            final_status = transitioned["status"]
        else:
            final_status = "review"

    return {
        "draft_id": str(draft_id),
        "status": final_status,
        "version": new_version,
        "saved": True,
        "published": False,
        "character_count": len(text),
        "changed": changed,
    }
