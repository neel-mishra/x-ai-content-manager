"""Admin-only read of cached research posts. No X API request, no publishing."""
import os
import secrets

import psycopg
from fastapi import APIRouter, Header, HTTPException

from app.x_oauth import _db

router = APIRouter()

# Initial transparent heuristic: useful for triage, not a model-generated judgment.
SIGNALS = {
    "coding agents": 4,
    "agentic coding": 4,
    "claude code": 4,
    "enterprise ai": 3,
    "internal tools": 4,
    "workflow": 2,
    "automation": 2,
    "gtm engineering": 4,
    "revops": 3,
    "production": 2,
    "deployment": 2,
    "adoption": 2,
    "evaluation": 2,
    "agents": 1,
    "llm": 1,
}


def rank_post(body: str):
    text = body.lower()
    hits = [term for term in SIGNALS if term in text]
    score = sum(SIGNALS[term] for term in hits)
    return min(score, 20), hits


@router.get("/api/research/review")
def review_research(x_admin_key: str | None = Header(default=None)):
    """Return at most 20 cached posts with traceable, rule-based relevance scores."""
    key = os.getenv("X_ADMIN_KEY")
    if not key:
        raise HTTPException(status_code=503, detail="Review endpoint not configured")
    if not x_admin_key or not secrets.compare_digest(x_admin_key, key):
        raise HTTPException(status_code=403, detail="Forbidden")
    try:
        with _db() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT x_post_id, author_handle, body, post_url, fetched_at "
                    "FROM source_posts ORDER BY fetched_at DESC, x_post_id DESC LIMIT 20"
                )
                records = cur.fetchall()
    except psycopg.Error:
        raise HTTPException(status_code=503, detail="Research cache unavailable")

    result = []
    for post_id, handle, body, url, fetched in records:
        score, hits = rank_post(body)
        result.append({
            "x_post_id": post_id,
            "author_handle": handle,
            "text": body,
            "url": url,
            "relevance_score": score,
            "matched_topics": hits,
            "fetched_at": fetched.isoformat() if fetched else None,
        })
    result.sort(key=lambda p: (-p["relevance_score"], p["x_post_id"]))
    return {
        "status": "ok",
        "posts": result,
        "count": len(result),
        "scoring": "Transparent keyword heuristic, not AI evaluation",
        "note": "Cached research only; no additional X requests or public actions.",
    }
