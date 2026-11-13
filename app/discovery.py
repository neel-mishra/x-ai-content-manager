"""Explicitly triggered, read-only X research ingestion. No engagement or publishing."""
import os
import secrets
from datetime import datetime, timezone, timedelta

import httpx
import psycopg
from cryptography.fernet import InvalidToken
from fastapi import APIRouter, Header, HTTPException

from app.x_oauth import _config, _db, EXPECTED_USERNAME

router = APIRouter()
SEARCH_URL = "https://api.x.com/2/tweets/search/recent"
# Narrow enough to start; broader editorial queries will be configurable later.
QUERY = '("coding agents" OR "enterprise AI" OR "GTM engineering") lang:en -is:retweet'
MAX_RESULTS = 10


@router.post("/api/research/discover")
def discover(x_admin_key: str | None = Header(default=None)):
    """One operator-triggered search; max 10 posts; persisted with deduplication."""
    cipher = _config()
    if not x_admin_key or not secrets.compare_digest(x_admin_key, os.environ["X_ADMIN_KEY"]):
        raise HTTPException(status_code=403, detail="Forbidden")
    try:
        with _db() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT access_token_encrypted, access_expires_at FROM x_oauth_credentials "
                    "WHERE lower(username) = %s", (EXPECTED_USERNAME,)
                )
                row = cur.fetchone()
    except psycopg.Error:
        raise HTTPException(status_code=503, detail="Research storage unavailable")
    if not row:
        raise HTTPException(status_code=409, detail="X account not connected")
    encrypted, expiry = row
    if not expiry or expiry < datetime.now(timezone.utc) + timedelta(minutes=2):
        raise HTTPException(status_code=409, detail="Token near expiry; run profile reader to refresh first")
    try:
        access = cipher.decrypt(encrypted.encode()).decode()
    except InvalidToken:
        raise HTTPException(status_code=503, detail="Cannot decrypt stored token")

    try:
        with httpx.Client(timeout=15.0) as client:
            response = client.get(
                SEARCH_URL,
                params={
                    "query": QUERY,
                    "max_results": MAX_RESULTS,
                    "tweet.fields": "created_at,author_id",
                    "expansions": "author_id",
                    "user.fields": "username",
                },
                headers={"Authorization": f"Bearer {access}"},
            )
            response.raise_for_status()
            payload = response.json()
    except httpx.HTTPStatusError as exc:
        # Return only an HTTP status and a bounded, explicitly allowlisted error code.
        # Never echo raw upstream bodies, headers, URLs, tokens, or request IDs.
        status = exc.response.status_code
        safe_code = "unknown"
        try:
            payload_error = exc.response.json()
            candidate = payload_error.get("type", "")
            known = {
                "https://api.x.com/2/problems/usage-capped": "usage_capped",
                "https://api.x.com/2/problems/client-forbidden": "client_forbidden",
                "https://api.x.com/2/problems/not-authorized-for-resource": "not_authorized",
                "https://api.x.com/2/problems/invalid-request": "invalid_request",
            }
            safe_code = known.get(candidate, "unknown")
        except (ValueError, AttributeError):
            pass
        raise HTTPException(
            status_code=429 if status == 429 else 502,
            detail={"error": "X search rejected", "upstream_status": status,
                    "category": safe_code, "retry": False},
        )
    except httpx.TimeoutException:
        raise HTTPException(status_code=504, detail="X search timed out; do not retry yet")
    except httpx.RequestError:
        raise HTTPException(status_code=502, detail="X API network request failed")
    except ValueError:
        raise HTTPException(status_code=502, detail="X API returned invalid JSON")

    authors = {str(u.get("id")): u.get("username") for u in payload.get("includes", {}).get("users", [])}
    posts = payload.get("data", [])
    added = 0
    try:
        with _db() as conn:
            with conn.cursor() as cur:
                for post in posts[:MAX_RESULTS]:
                    post_id = str(post["id"])
                    author_id = str(post.get("author_id", ""))
                    handle = authors.get(author_id)
                    url = f"https://x.com/{handle}/status/{post_id}" if handle else f"https://x.com/i/status/{post_id}"
                    cur.execute(
                        "INSERT INTO source_posts "
                        "(x_post_id,author_x_id,author_handle,body,created_at,source_query,post_url) "
                        "VALUES (%s,%s,%s,%s,%s,%s,%s) ON CONFLICT (x_post_id) DO NOTHING",
                        (post_id, author_id or None, handle, post["text"],
                         post.get("created_at"), QUERY, url)
                    )
                    added += cur.rowcount
    except (psycopg.Error, KeyError):
        raise HTTPException(status_code=503, detail="Could not persist research results")
    return {
        "status": "ok", "query": QUERY, "retrieved": len(posts),
        "newly_saved": added, "maximum_per_run": MAX_RESULTS,
        "note": "Read-only search, no posts or engagement actions published."
    }
