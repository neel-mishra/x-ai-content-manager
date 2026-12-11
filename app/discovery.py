"""Explicitly triggered, read-only X research ingestion. No engagement or publishing."""
from __future__ import annotations

import hashlib
import os
import secrets
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx
import psycopg
from cryptography.fernet import InvalidToken
from fastapi import APIRouter, Header, HTTPException

from app import x_api_repo
from app.x_oauth import (
    EXPECTED_USERNAME,
    XRateLimitError,
    XUnauthorizedError,
    _config,
    _db,
    refresh_x_oauth_tokens,
    request_with_resilience,
)

router = APIRouter()
SEARCH_URL = "https://api.x.com/2/tweets/search/recent"
# Narrow enough to start; broader editorial queries will be configurable later.
QUERY = '("coding agents" OR "enterprise AI" OR "GTM engineering") lang:en -is:retweet'
MAX_RESULTS = 10


def source_key_for_query(query: str) -> str:
    """Return a deterministic cursor key for a discovery query."""
    digest = hashlib.sha256(query.encode("utf-8")).hexdigest()[:16]
    return f"search_recent:{digest}"


def _id_sort_key(post_id: str) -> tuple[int, int | str]:
    if post_id.isdigit():
        return (1, int(post_id))
    return (0, post_id)


def _resolve_newest_id(
    payload: dict[str, Any],
    posts: list[dict[str, Any]],
    current_since_id: str | None,
) -> str | None:
    """Determine the highest post ID ingested without moving the cursor backwards."""
    candidates: list[str] = []
    for post in posts:
        pid = post.get("id")
        if pid is not None and str(pid).strip():
            candidates.append(str(pid).strip())

    # Only trust meta.newest_id when all returned posts fit within MAX_RESULTS.
    if len(posts) <= MAX_RESULTS:
        meta = payload.get("meta")
        if isinstance(meta, dict):
            meta_newest = meta.get("newest_id")
            if meta_newest is not None and str(meta_newest).strip():
                candidates.append(str(meta_newest).strip())

    if not candidates:
        return None

    best = max(candidates, key=_id_sort_key)
    if current_since_id and _id_sort_key(best) <= _id_sort_key(current_since_id):
        return None
    return best


def discover_with_cursor(
    *,
    access_token: str,
    query: str = QUERY,
    source_key: str | None = None,
    max_results: int = MAX_RESULTS,
    refresh_fn=None,
    client: httpx.Client | None = None,
) -> dict[str, Any]:
    """Run one cursor-aware discovery fetch and persist new posts + cursor atomically."""
    resolved_key = source_key or source_key_for_query(query)
    since_id = x_api_repo.get_discovery_cursor(resolved_key)

    params: dict[str, Any] = {
        "query": query,
        "max_results": max_results,
        "tweet.fields": "created_at,author_id",
        "expansions": "author_id",
        "user.fields": "username",
    }
    if since_id:
        params["since_id"] = since_id

    if client is not None:
        response, _rate_limit = request_with_resilience(
            client,
            "GET",
            SEARCH_URL,
            access_token=access_token,
            refresh_fn=refresh_fn,
            usage_logger=x_api_repo.log_x_api_usage,
            params=params,
        )
        response.raise_for_status()
        payload = response.json()
    else:
        with httpx.Client(timeout=15.0) as managed_client:
            response, _rate_limit = request_with_resilience(
                managed_client,
                "GET",
                SEARCH_URL,
                access_token=access_token,
                refresh_fn=refresh_fn,
                usage_logger=x_api_repo.log_x_api_usage,
                params=params,
            )
            response.raise_for_status()
            payload = response.json()

    authors = {
        str(u.get("id")): u.get("username")
        for u in payload.get("includes", {}).get("users", [])
    }
    raw_posts = payload.get("data", []) or []
    posts = raw_posts[:max_results]
    new_since_id = _resolve_newest_id(payload, posts, since_id)

    added = 0
    with x_api_repo.transaction() as conn:
        for post in posts:
            post_id = str(post["id"])
            author_id = str(post.get("author_id", ""))
            handle = authors.get(author_id)
            url = (
                f"https://x.com/{handle}/status/{post_id}"
                if handle
                else f"https://x.com/i/status/{post_id}"
            )
            cur = conn.execute(
                "INSERT INTO source_posts "
                "(x_post_id,author_x_id,author_handle,body,created_at,source_query,post_url) "
                "VALUES (%s,%s,%s,%s,%s,%s,%s) ON CONFLICT (x_post_id) DO NOTHING",
                (
                    post_id,
                    author_id or None,
                    handle,
                    post["text"],
                    post.get("created_at"),
                    query,
                    url,
                ),
            )
            added += cur.rowcount
        if new_since_id:
            x_api_repo.set_discovery_cursor(resolved_key, new_since_id, conn=conn)

    return {
        "status": "ok",
        "query": query,
        "source_key": resolved_key,
        "since_id": since_id,
        "newest_id": new_since_id or since_id,
        "retrieved": len(raw_posts),
        "newly_saved": added,
        "maximum_per_run": max_results,
        "note": "Read-only search, no posts or engagement actions published.",
    }


@router.post("/api/research/discover")
def discover(x_admin_key: str | None = Header(default=None)):
    """One operator-triggered search; max 10 posts; persisted with deduplication and cursor."""
    cipher = _config()
    if not x_admin_key or not secrets.compare_digest(x_admin_key, os.environ["X_ADMIN_KEY"]):
        raise HTTPException(status_code=403, detail="Forbidden")
    try:
        with _db() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT x_user_id, access_token_encrypted, refresh_token_encrypted, "
                    "access_expires_at FROM x_oauth_credentials "
                    "WHERE lower(username) = %s",
                    (EXPECTED_USERNAME,),
                )
                row = cur.fetchone()
    except psycopg.Error:
        raise HTTPException(status_code=503, detail="Research storage unavailable")
    if not row:
        raise HTTPException(status_code=409, detail="X account not connected")
    user_id, encrypted, encrypted_refresh, expiry = row
    if not expiry or expiry < datetime.now(timezone.utc) + timedelta(minutes=2):
        raise HTTPException(status_code=409, detail="Token near expiry; run profile reader to refresh first")
    try:
        access = cipher.decrypt(encrypted.encode()).decode()
        refresh = cipher.decrypt(encrypted_refresh.encode()).decode() if encrypted_refresh else None
    except InvalidToken:
        raise HTTPException(status_code=503, detail="Cannot decrypt stored token")

    def renew_token() -> str:
        nonlocal refresh
        if not refresh:
            raise HTTPException(status_code=502, detail="X token refresh unavailable")
        fresh_access, refresh = refresh_x_oauth_tokens(str(user_id), refresh, cipher)
        return fresh_access

    try:
        return discover_with_cursor(
            access_token=access,
            query=QUERY,
            max_results=MAX_RESULTS,
            refresh_fn=renew_token if refresh else None,
        )
    except XRateLimitError:
        raise HTTPException(
            status_code=429,
            detail={
                "error": "X search rejected",
                "upstream_status": 429,
                "category": "rate_limited",
                "retry": False,
            },
        )
    except XUnauthorizedError:
        raise HTTPException(
            status_code=502,
            detail={
                "error": "X search rejected",
                "upstream_status": 401,
                "category": "unauthorized",
                "retry": False,
            },
        )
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
            detail={
                "error": "X search rejected",
                "upstream_status": status,
                "category": safe_code,
                "retry": False,
            },
        )
    except httpx.TimeoutException:
        raise HTTPException(status_code=504, detail="X search timed out; do not retry yet")
    except httpx.RequestError:
        raise HTTPException(status_code=502, detail="X API network request failed")
    except (psycopg.Error, KeyError, ValueError):
        raise HTTPException(status_code=503, detail="Could not persist research results")
