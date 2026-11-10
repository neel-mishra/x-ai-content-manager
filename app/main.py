"""Minimal private development API. Add user authentication before any public deployment."""
import os
from fastapi import FastAPI, HTTPException
from dotenv import load_dotenv
import psycopg
from psycopg.rows import dict_row

load_dotenv()
app = FastAPI(title="Neel AI Content Manager", version="0.1.0")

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
