"""Minimal private development API. Add user authentication before any public deployment."""
import os
from fastapi import FastAPI, HTTPException
from dotenv import load_dotenv
import psycopg
from psycopg.rows import dict_row

load_dotenv()
app = FastAPI(title="Neel AI Content Manager", version="0.2.0")

from app.x_oauth import router as x_oauth_router
app.include_router(x_oauth_router)
from app.discovery import router as discovery_router
app.include_router(discovery_router)
from app.review import router as research_review_router
app.include_router(research_review_router)
from app.editorial import router as editorial_router
app.include_router(editorial_router)
from app.generation import router as generation_router
app.include_router(generation_router)
from app.approval_api import router as approval_api_router
app.include_router(approval_api_router)
from app.approval_dashboard import router as approval_dashboard_router
app.include_router(approval_dashboard_router)
from app.voice_critic import router as voice_critic_router
app.include_router(voice_critic_router)
from app.content_ops import router as content_ops_router
app.include_router(content_ops_router)
from app.operations_dashboard import router as operations_dashboard_router
app.include_router(operations_dashboard_router)
from app.simple_workflow import router as simple_workflow_router
app.include_router(simple_workflow_router)

@app.get("/health")
def health():
    return {"status": "ok", "service": "neel-ai-content-manager"}

@app.get("/api/drafts")
def drafts():
    # Local development only; require authentication before deploying publicly.
    if os.getenv("APP_ENV", "development") != "development":
        raise HTTPException(status_code=403, detail="Authentication not implemented")
    url = os.getenv("DATABASE_URL")
    if not url:
        raise HTTPException(status_code=503, detail="DATABASE_URL not configured")
    with psycopg.connect(url, row_factory=dict_row) as conn:
        return conn.execute(
            "SELECT id, kind, body, status, created_at FROM drafts ORDER BY created_at DESC LIMIT 50"
        ).fetchall()

@app.get("/health/database")
def database_health():
    """Check database connectivity and required schema without exposing records."""
    url = os.getenv("DATABASE_URL")
    if not url:
        raise HTTPException(status_code=503, detail="Database unavailable")
    required = {
        "approvals", "drafts", "ideas", "post_metrics",
        "scheduled_posts", "source_accounts"
    }
    try:
        with psycopg.connect(url, connect_timeout=5) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT table_name FROM information_schema.tables "
                    "WHERE table_schema = 'public'"
                )
                existing = {row[0] for row in cur.fetchall()}
        if not required.issubset(existing):
            raise HTTPException(status_code=503, detail="Database unavailable")
    except psycopg.Error:
        raise HTTPException(status_code=503, detail="Database unavailable")
    return {"status": "ok", "database": "connected", "schema": "ready"}
