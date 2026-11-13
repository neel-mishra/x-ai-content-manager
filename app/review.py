"""Admin-only read of cached research posts. No X API request, no publishing."""
import os
import secrets

import psycopg
from fastapi import APIRouter, Header, HTTPException

from app.x_oauth import _db

router = APIRouter()

# Transparent research triage. Scores are hypotheses, not model judgments.
# Prefer operational mechanisms over repetitive tool keywords.
SIGNALS = {
    "knowledge management": 5, "company brain": 6, "second brain": 4,
    "institutional memory": 6, "team context": 5, "decisions": 2,
    "ground truth": 6, "evaluation": 4, "evals": 3, "requirement": 3,
    "policies": 2, "business rules": 4, "reliability": 3,
    "internal tools": 6, "operational": 3, "workflow": 3,
    "automation": 3, "production": 4, "deployment": 3,
    "adoption": 4, "gtm engineering": 5, "revops": 4,
    "coding agents": 2, "agentic coding": 2, "claude code": 2,
    "enterprise ai": 2, "agents": 1, "llm": 1,
}
PROMO_SIGNALS = ("free beta", "sign up", "limited offer", "use my code", "book a demo")


def rank_post(body: str):
    text = body.lower()
    hits = [term for term in SIGNALS if term in text]
    score = sum(SIGNALS[term] for term in hits)
    promos = [term for term in PROMO_SIGNALS if term in text]
    score = max(0, min(score, 30) - (4 if promos else 0))
    return score, hits, promos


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
        score, hits, promos = rank_post(body)
        result.append({
            "x_post_id": post_id,
            "author_handle": handle,
            "text": body,
            "url": url,
            "relevance_score": score,
            "matched_topics": hits,
            "promotional_signals": promos,
            "fetched_at": fetched.isoformat() if fetched else None,
        })
    result.sort(key=lambda p: (-p["relevance_score"], p["x_post_id"]))
    return {
        "status": "ok",
        "posts": result,
        "count": len(result),
        "scoring": "Operational relevance heuristic with promotional signals; not AI evaluation",
        "note": "Cached research only; no additional X requests or public actions.",
    }
