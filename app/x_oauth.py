"""X OAuth 2.0 PKCE onboarding and resilient X API primitives. No live publishing actions."""
from __future__ import annotations

import base64
import hashlib
import math
import os
import random
import re
import secrets
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import urlencode, urlparse
from uuid import UUID

import httpx
import psycopg
from cryptography.fernet import Fernet, InvalidToken
from fastapi import APIRouter, Header, HTTPException, Query
from fastapi.responses import PlainTextResponse

from app import x_api_repo

router = APIRouter()
AUTH_URL = "https://x.com/i/oauth2/authorize"
TOKEN_URL = "https://api.x.com/2/oauth2/token"
ME_URL = "https://api.x.com/2/users/me"
SCOPES = "tweet.read tweet.write users.read offline.access"
EXPECTED_USERNAME = "neelmishh"

PLAIN_POST_COST_USD = 0.015
URL_POST_COST_USD = 0.20
DEFAULT_MAX_RETRIES = 3
DEFAULT_BACKOFF_BASE_SECONDS = 1.0
DEFAULT_BACKOFF_MAX_SECONDS = 30.0

_URL_PATTERN = re.compile(
    r"(?i)\b(?:https?://[^\s]+|www\.[^\s]+\.[^\s]+|[a-z0-9-]+\.(?:com|org|net|io|ai|dev|co|app|xyz)/[^\s]*)"
)


class XApiError(RuntimeError):
    """Base error for resilient X API client and publish guard failures."""


class XUnauthorizedError(XApiError):
    """Raised when X returns HTTP 401 and token refresh is unavailable or already retried."""

    def __init__(
        self,
        message: str,
        *,
        response: httpx.Response | None = None,
        rate_limit: RateLimitInfo | None = None,
    ):
        super().__init__(message)
        self.response = response
        self.rate_limit = rate_limit


class XRateLimitError(XApiError):
    """Raised when X returns HTTP 429 and retry budget is exhausted."""

    def __init__(
        self,
        message: str,
        *,
        response: httpx.Response | None = None,
        rate_limit: RateLimitInfo | None = None,
        attempts: int = 0,
    ):
        super().__init__(message)
        self.response = response
        self.rate_limit = rate_limit
        self.attempts = attempts


class DuplicatePublishError(XApiError):
    """Raised when a publish dispatch is refused due to existing x_post_id or in-flight state."""

    def __init__(
        self,
        message: str,
        *,
        reason: str,
        x_post_id: str | None = None,
        publish_idempotency_key: str | None = None,
    ):
        super().__init__(message)
        self.reason = reason
        self.x_post_id = x_post_id
        self.publish_idempotency_key = publish_idempotency_key


class PublishDisabledError(XApiError):
    """Raised when publish guard passes but no live X dispatcher is wired up."""


@dataclass(frozen=True)
class RateLimitInfo:
    """Parsed X API rate-limit header metadata."""

    remaining: int | None = None
    reset_epoch: int | None = None
    reset_at: datetime | None = None
    retry_after_seconds: float | None = None


def estimate_post_cost_usd(text: str | None) -> float:
    """Estimate X API post cost: $0.20 for URL-bearing posts, $0.015 for plain posts."""
    if not text:
        return PLAIN_POST_COST_USD
    if _URL_PATTERN.search(text):
        return URL_POST_COST_USD
    return PLAIN_POST_COST_USD


def _parse_non_negative_int(raw: Any) -> int | None:
    if raw is None:
        return None
    try:
        value = int(str(raw).strip())
    except (ValueError, TypeError):
        return None
    return value if value >= 0 else None


def _parse_non_negative_float(raw: Any) -> float | None:
    if raw is None:
        return None
    try:
        value = float(str(raw).strip())
    except (ValueError, TypeError):
        return None
    if not math.isfinite(value) or value < 0:
        return None
    return value


def parse_rate_limit_headers(headers: Mapping[str, str] | None) -> RateLimitInfo:
    """Defensively parse x-rate-limit-remaining, x-rate-limit-reset, and retry-after."""
    if not headers or not isinstance(headers, Mapping):
        return RateLimitInfo()
    normalized = {str(k).lower(): v for k, v in headers.items()}
    remaining = _parse_non_negative_int(normalized.get("x-rate-limit-remaining"))
    reset_epoch = _parse_non_negative_int(normalized.get("x-rate-limit-reset"))
    reset_at: datetime | None = None
    if reset_epoch is not None:
        try:
            reset_at = datetime.fromtimestamp(reset_epoch, tz=timezone.utc)
        except (OverflowError, OSError, ValueError):
            reset_at = None
    retry_after = _parse_non_negative_float(normalized.get("retry-after"))
    return RateLimitInfo(
        remaining=remaining,
        reset_epoch=reset_epoch,
        reset_at=reset_at,
        retry_after_seconds=retry_after,
    )


def compute_backoff_delay(
    attempt: int,
    *,
    base_delay: float = DEFAULT_BACKOFF_BASE_SECONDS,
    max_delay: float = DEFAULT_BACKOFF_MAX_SECONDS,
    retry_after_seconds: float | None = None,
    random_fn: Callable[[], float] | None = None,
) -> float:
    """Compute bounded exponential backoff with jitter for HTTP 429 retries."""
    step = max(0, int(attempt))
    base = max(0.0, float(base_delay))
    cap = max(base, float(max_delay))
    exp = min(cap, base * (2 ** step))
    raw_rand = random_fn() if random_fn is not None else random.random()
    try:
        rand_unit = min(1.0, max(0.0, float(raw_rand)))
    except (TypeError, ValueError):
        rand_unit = 0.0
    delay = min(cap, exp + rand_unit * (exp * 0.25))
    if retry_after_seconds is not None and math.isfinite(retry_after_seconds) and retry_after_seconds >= 0:
        delay = min(cap, max(delay, retry_after_seconds))
    return delay


def _safe_log_usage(
    usage_logger: Callable[[str, int | None, float, dict[str, Any]], Any] | None,
    endpoint: str,
    status: int | None,
    cost_usd: float,
    meta: dict[str, Any],
) -> None:
    if usage_logger is None:
        return
    try:
        usage_logger(endpoint, status, cost_usd, meta)
    except Exception:
        # Telemetry must never break the primary X API request flow.
        pass


_USAGE_CAPPED_MARKERS = (
    "usage-capped",
    "usage_capped",
    "usage cap",
    "spending cap",
    "credit",
    "payment required",
    "quota exceeded",
    "insufficient credit",
)


def _response_is_usage_capped(response: httpx.Response) -> bool:
    """Return True when a 429 is a non-retryable usage-cap / credit-exhausted reply.

    X reports cap/credit exhaustion as HTTP 429 with a problem ``type`` such as
    ``https://api.x.com/2/problems/usage-capped``. That will not clear by
    retrying, so the resilience loop must fail fast instead of backing off.
    """
    try:
        payload = response.json()
    except (ValueError, TypeError):
        return False
    if not isinstance(payload, Mapping):
        return False
    parts: list[str] = []

    def _collect(obj: Any) -> None:
        if not isinstance(obj, Mapping):
            return
        for key in ("type", "title", "detail", "reason", "message", "error"):
            value = obj.get(key)
            if isinstance(value, str):
                parts.append(value.lower())
        nested = obj.get("errors")
        if isinstance(nested, list):
            for item in nested:
                _collect(item)

    _collect(payload)
    haystack = " ".join(parts)
    return any(marker in haystack for marker in _USAGE_CAPPED_MARKERS)


def request_with_resilience(
    client: httpx.Client,
    method: str,
    url: str,
    *,
    access_token: str | None = None,
    headers: Mapping[str, str] | None = None,
    refresh_fn: Callable[[], str] | None = None,
    max_retries: int = DEFAULT_MAX_RETRIES,
    base_delay: float = DEFAULT_BACKOFF_BASE_SECONDS,
    max_delay: float = DEFAULT_BACKOFF_MAX_SECONDS,
    sleep_fn: Callable[[float], Any] | None = None,
    random_fn: Callable[[], float] | None = None,
    usage_logger: Callable[[str, int | None, float, dict[str, Any]], Any] | None = None,
    cost_usd: float = 0.0,
    **request_kwargs: Any,
) -> tuple[httpx.Response, RateLimitInfo]:
    """Execute an X API request with single-shot 401 refresh and bounded 429 backoff."""
    sleeper = sleep_fn if sleep_fn is not None else time.sleep
    endpoint = urlparse(url).path or url
    current_token = access_token
    refreshed = False
    retries_429 = 0

    while True:
        req_headers = dict(headers or {})
        if current_token:
            req_headers["Authorization"] = f"Bearer {current_token}"

        response = client.request(method, url, headers=req_headers, **request_kwargs)
        rate_limit = parse_rate_limit_headers(response.headers)
        _safe_log_usage(
            usage_logger,
            endpoint,
            response.status_code,
            cost_usd if response.status_code < 400 else 0.0,
            {
                "method": method.upper(),
                "rate_limit_remaining": rate_limit.remaining,
                "rate_limit_reset": rate_limit.reset_epoch,
                "retry_429_attempt": retries_429,
                "after_token_refresh": refreshed,
            },
        )

        if response.status_code == 401:
            if not refreshed and refresh_fn is not None:
                refreshed = True
                current_token = refresh_fn()
                continue
            raise XUnauthorizedError(
                "X API returned HTTP 401 Unauthorized",
                response=response,
                rate_limit=rate_limit,
            )

        if response.status_code == 429:
            if _response_is_usage_capped(response):
                raise XRateLimitError(
                    "X API usage cap or credit exhausted; not retrying",
                    response=response,
                    rate_limit=rate_limit,
                    attempts=retries_429 + 1,
                )
            if retries_429 >= max_retries:
                raise XRateLimitError(
                    "X API rate limit exceeded after retries",
                    response=response,
                    rate_limit=rate_limit,
                    attempts=retries_429 + 1,
                )
            delay = compute_backoff_delay(
                retries_429,
                base_delay=base_delay,
                max_delay=max_delay,
                retry_after_seconds=rate_limit.retry_after_seconds,
                random_fn=random_fn,
            )
            retries_429 += 1
            sleeper(delay)
            continue

        return response, rate_limit


def _extract_x_post_id(dispatch_result: Any) -> str:
    if isinstance(dispatch_result, str) and dispatch_result.strip():
        return dispatch_result.strip()
    if isinstance(dispatch_result, Mapping):
        for key in ("x_post_id", "id"):
            val = dispatch_result.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
        data = dispatch_result.get("data")
        if isinstance(data, Mapping) and isinstance(data.get("id"), str) and data["id"].strip():
            return data["id"].strip()
    raise ValueError("Dispatch result did not include a valid x_post_id")


def guarded_publish_post(
    *,
    publish_idempotency_key: str,
    body: str,
    draft_id: UUID | str | None = None,
    scheduled_post_id: UUID | str | None = None,
    existing_x_post_id: str | None = None,
    publish_in_flight: bool = False,
    dispatch_fn: Callable[[str, str], Any] | None = None,
    conn: psycopg.Connection | None = None,
) -> dict[str, Any]:
    """Idempotency guard before publishing. Refuses duplicates; wires no live X dispatcher."""
    if not publish_idempotency_key or not str(publish_idempotency_key).strip():
        raise ValueError("publish_idempotency_key must be non-empty")

    if existing_x_post_id:
        raise DuplicatePublishError(
            "Publish refused: x_post_id already exists",
            reason="x_post_id_exists",
            x_post_id=existing_x_post_id,
            publish_idempotency_key=publish_idempotency_key,
        )
    if publish_in_flight:
        raise DuplicatePublishError(
            "Publish refused: publish already in flight",
            reason="publish_in_flight",
            publish_idempotency_key=publish_idempotency_key,
        )

    claim = x_api_repo.claim_publish_slot(
        publish_idempotency_key=publish_idempotency_key,
        draft_id=draft_id,
        scheduled_post_id=scheduled_post_id,
        conn=conn,
    )
    if not claim["claimed"]:
        raise DuplicatePublishError(
            f"Publish refused: {claim['reason']}",
            reason=str(claim["reason"]),
            x_post_id=claim.get("x_post_id"),
            publish_idempotency_key=claim.get("publish_idempotency_key"),
        )

    if dispatch_fn is None:
        x_api_repo.release_publish_slot(
            draft_id=draft_id,
            scheduled_post_id=scheduled_post_id,
            error_message="Live X publishing is not wired up",
            conn=conn,
        )
        raise PublishDisabledError(
            "Live X publishing is disabled; no X dispatcher is wired up."
        )

    estimated_cost = estimate_post_cost_usd(body)
    try:
        raw_result = dispatch_fn(body, publish_idempotency_key)
        new_x_post_id = _extract_x_post_id(raw_result)
    except Exception as exc:
        x_api_repo.release_publish_slot(
            draft_id=draft_id,
            scheduled_post_id=scheduled_post_id,
            error_message=str(exc)[:500],
            conn=conn,
        )
        raise

    x_api_repo.complete_publish_slot(
        x_post_id=new_x_post_id,
        publish_idempotency_key=publish_idempotency_key,
        draft_id=draft_id,
        scheduled_post_id=scheduled_post_id,
        conn=conn,
    )
    try:
        x_api_repo.log_x_api_usage(
            "/2/tweets",
            201,
            estimated_cost,
            {
                "publish_idempotency_key": publish_idempotency_key,
                "x_post_id": new_x_post_id,
                "draft_id": str(draft_id) if draft_id else None,
                "scheduled_post_id": str(scheduled_post_id) if scheduled_post_id else None,
            },
            conn=conn,
        )
    except psycopg.Error:
        pass

    return {
        "status": "published",
        "x_post_id": new_x_post_id,
        "publish_idempotency_key": publish_idempotency_key,
        "estimated_cost_usd": estimated_cost,
    }


def _config():
    names = ("DATABASE_URL", "X_CLIENT_ID", "X_CLIENT_SECRET", "X_REDIRECT_URI",
             "X_TOKEN_ENCRYPTION_KEY", "X_ADMIN_KEY")
    if any(not os.getenv(k) for k in names):
        raise HTTPException(status_code=503, detail="OAuth not configured")
    redirect = os.environ["X_REDIRECT_URI"]
    parsed = urlparse(redirect)
    if parsed.scheme != "https" or parsed.query or parsed.fragment:
        raise HTTPException(status_code=503, detail="Invalid OAuth redirect configuration")
    try:
        cipher = Fernet(os.environ["X_TOKEN_ENCRYPTION_KEY"].encode())
    except (ValueError, TypeError):
        raise HTTPException(status_code=503, detail="Invalid encryption configuration")
    return cipher


def _db():
    return psycopg.connect(os.environ["DATABASE_URL"], connect_timeout=5)


def refresh_x_oauth_tokens(
    user_id: str,
    current_refresh: str,
    cipher: Fernet,
) -> tuple[str, str]:
    """Refresh OAuth access/refresh tokens with X and persist rotated secrets before use."""
    try:
        with httpx.Client(timeout=15.0) as client:
            response = client.post(
                TOKEN_URL,
                data={"grant_type": "refresh_token", "refresh_token": current_refresh},
                auth=(os.environ["X_CLIENT_ID"], os.environ["X_CLIENT_SECRET"]),
            )
            response.raise_for_status()
            payload = response.json()
            fresh_access = payload["access_token"]
            fresh_refresh = payload.get("refresh_token", current_refresh)
            fresh_expiry = datetime.now(timezone.utc) + timedelta(
                seconds=max(0, int(payload.get("expires_in", 7200)))
            )
    except (httpx.HTTPError, KeyError, ValueError):
        raise HTTPException(status_code=502, detail="X token refresh failed")
    # Persist rotated refresh token before attempting any resource read.
    try:
        with _db() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "UPDATE x_oauth_credentials SET "
                    "access_token_encrypted=%s, refresh_token_encrypted=%s, "
                    "access_expires_at=%s, updated_at=now() "
                    "WHERE x_user_id=%s",
                    (cipher.encrypt(fresh_access.encode()).decode(),
                     cipher.encrypt(fresh_refresh.encode()).decode(),
                     fresh_expiry, user_id),
                )
    except psycopg.Error:
        raise HTTPException(status_code=503, detail="Refreshed credentials could not be saved")
    return fresh_access, fresh_refresh


@router.post("/api/x/oauth/start")
def start_oauth(x_admin_key: str | None = Header(default=None)):
    """Requires private bootstrap key. Returns an X authorization URL, not a token."""
    cipher = _config()
    if not x_admin_key or not secrets.compare_digest(x_admin_key, os.environ["X_ADMIN_KEY"]):
        raise HTTPException(status_code=403, detail="Forbidden")
    verifier = secrets.token_urlsafe(64)
    challenge = base64.urlsafe_b64encode(
        hashlib.sha256(verifier.encode()).digest()
    ).decode().rstrip("=")
    state = secrets.token_urlsafe(32)
    digest = hashlib.sha256(state.encode()).hexdigest()
    expires = datetime.now(timezone.utc) + timedelta(minutes=10)
    try:
        with _db() as conn:
            with conn.cursor() as cur:
                cur.execute("DELETE FROM x_oauth_pending WHERE expires_at < now()")
                cur.execute(
                    "INSERT INTO x_oauth_pending(state_digest,encrypted_verifier,expires_at) "
                    "VALUES (%s,%s,%s)",
                    (digest, cipher.encrypt(verifier.encode()).decode(), expires),
                )
    except psycopg.Error:
        raise HTTPException(status_code=503, detail="OAuth storage unavailable")
    params = {
        "response_type": "code",
        "client_id": os.environ["X_CLIENT_ID"],
        "redirect_uri": os.environ["X_REDIRECT_URI"],
        "scope": SCOPES,
        "state": state,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
    }
    return {"authorization_url": AUTH_URL + "?" + urlencode(params)}


@router.get("/api/x/oauth/callback", response_class=PlainTextResponse)
def oauth_callback(
    state: str | None = Query(default=None),
    code: str | None = Query(default=None),
    error: str | None = Query(default=None),
):
    """One-time state verification followed by confidential-client token exchange."""
    cipher = _config()
    if error:
        raise HTTPException(status_code=400, detail="Authorization denied")
    if not state or not code or len(state) > 256 or len(code) > 2048:
        raise HTTPException(status_code=400, detail="Invalid authorization response")
    digest = hashlib.sha256(state.encode()).hexdigest()
    try:
        with _db() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "DELETE FROM x_oauth_pending "
                    "WHERE state_digest = %s AND expires_at > now() "
                    "RETURNING encrypted_verifier", (digest,)
                )
                row = cur.fetchone()
        if not row:
            raise HTTPException(status_code=400, detail="Authorization state expired or invalid")
        verifier = cipher.decrypt(row[0].encode()).decode()
    except psycopg.Error:
        raise HTTPException(status_code=503, detail="OAuth storage unavailable")
    except (InvalidToken, ValueError):
        raise HTTPException(status_code=400, detail="Invalid authorization state")

    try:
        with httpx.Client(timeout=15.0) as client:
            response = client.post(
                TOKEN_URL,
                data={
                    "grant_type": "authorization_code",
                    "code": code,
                    "redirect_uri": os.environ["X_REDIRECT_URI"],
                    "code_verifier": verifier,
                },
                auth=(os.environ["X_CLIENT_ID"], os.environ["X_CLIENT_SECRET"]),
            )
            response.raise_for_status()
            tokens = response.json()
            access = tokens["access_token"]
            refresh = tokens["refresh_token"]
            me_response = client.get(ME_URL, headers={"Authorization": f"Bearer {access}"})
            me_response.raise_for_status()
            person = me_response.json()["data"]
    except (httpx.HTTPError, KeyError, ValueError):
        raise HTTPException(status_code=502, detail="X authorization exchange failed")

    username = str(person.get("username", ""))
    if username.lower() != EXPECTED_USERNAME:
        raise HTTPException(status_code=403, detail="Unexpected X account")
    user_id = str(person["id"])
    expires = datetime.now(timezone.utc) + timedelta(seconds=max(0, int(tokens.get("expires_in", 7200))))
    try:
        with _db() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "INSERT INTO x_oauth_credentials "
                    "(x_user_id,username,access_token_encrypted,refresh_token_encrypted,"
                    "access_expires_at,scopes,updated_at) VALUES (%s,%s,%s,%s,%s,%s,now()) "
                    "ON CONFLICT (x_user_id) DO UPDATE SET "
                    "username=EXCLUDED.username, "
                    "access_token_encrypted=EXCLUDED.access_token_encrypted, "
                    "refresh_token_encrypted=EXCLUDED.refresh_token_encrypted, "
                    "access_expires_at=EXCLUDED.access_expires_at, "
                    "scopes=EXCLUDED.scopes, updated_at=now()",
                    (
                        user_id, username, cipher.encrypt(access.encode()).decode(),
                        cipher.encrypt(refresh.encode()).decode(), expires,
                        tokens.get("scope", SCOPES),
                    ),
                )
    except psycopg.Error:
        raise HTTPException(status_code=503, detail="Credential storage unavailable")
    return PlainTextResponse(
        "X account @neelmishh connected successfully. You can close this tab.",
        headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"},
    )


@router.get("/api/x/connection-status")
def connection_status(x_admin_key: str | None = Header(default=None)):
    """Authenticated, database-only check. Never return OAuth credentials."""
    _config()
    if not x_admin_key or not secrets.compare_digest(x_admin_key, os.environ["X_ADMIN_KEY"]):
        raise HTTPException(status_code=403, detail="Forbidden")
    try:
        with _db() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT username, access_expires_at, scopes "
                    "FROM x_oauth_credentials WHERE lower(username) = %s",
                    (EXPECTED_USERNAME,)
                )
                row = cur.fetchone()
    except psycopg.Error:
        raise HTTPException(status_code=503, detail="OAuth storage unavailable")
    if not row:
        return {"connected": False, "account": EXPECTED_USERNAME}
    username, expires, scopes = row
    return {
        "connected": True,
        "account": username,
        "access_token_expired": bool(expires and expires <= datetime.now(timezone.utc)),
        "has_refresh_permission": "offline.access" in (scopes or "").split(),
        "note": "Stored connection verified; this endpoint does not call X."
    }


@router.post("/api/x/profile/read")
def read_x_profile(x_admin_key: str | None = Header(default=None)):
    """One explicitly requested X API read; no posting, searches, or background polling."""
    cipher = _config()
    if not x_admin_key or not secrets.compare_digest(x_admin_key, os.environ["X_ADMIN_KEY"]):
        raise HTTPException(status_code=403, detail="Forbidden")

    try:
        with _db() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT x_user_id, access_token_encrypted, refresh_token_encrypted, "
                    "access_expires_at FROM x_oauth_credentials "
                    "WHERE lower(username) = %s", (EXPECTED_USERNAME,)
                )
                row = cur.fetchone()
    except psycopg.Error:
        raise HTTPException(status_code=503, detail="Credential storage unavailable")
    if not row:
        raise HTTPException(status_code=409, detail="X account not connected")

    user_id, encrypted_access, encrypted_refresh, expiry = row
    try:
        access = cipher.decrypt(encrypted_access.encode()).decode()
        refresh = cipher.decrypt(encrypted_refresh.encode()).decode()
    except InvalidToken:
        raise HTTPException(status_code=503, detail="Stored credentials could not be decrypted")

    def renew_token() -> str:
        nonlocal refresh
        fresh_access, refresh = refresh_x_oauth_tokens(user_id, refresh, cipher)
        return fresh_access

    if expiry is None or expiry <= datetime.now(timezone.utc) + timedelta(seconds=90):
        access = renew_token()

    try:
        with httpx.Client(timeout=15.0) as client:
            response, _rate_limit = request_with_resilience(
                client,
                "GET",
                ME_URL,
                access_token=access,
                refresh_fn=renew_token,
                usage_logger=x_api_repo.log_x_api_usage,
                params={"user.fields": "created_at,description,public_metrics,profile_image_url"},
            )
            response.raise_for_status()
            profile = response.json()["data"]
    except XRateLimitError:
        raise HTTPException(status_code=429, detail="X profile read rate-limited")
    except XUnauthorizedError:
        raise HTTPException(status_code=502, detail="X profile read unauthorized after token refresh")
    except (httpx.HTTPError, KeyError, ValueError):
        raise HTTPException(status_code=502, detail="X profile read failed")

    if str(profile.get("id", "")) != str(user_id) or str(profile.get("username", "")).lower() != EXPECTED_USERNAME:
        raise HTTPException(status_code=409, detail="Authorized X account does not match")

    # Return only bounded public profile fields, never tokens or raw API responses.
    metrics = profile.get("public_metrics", {})
    return {
        "status": "ok",
        "account": EXPECTED_USERNAME,
        "profile": {
            "name": profile.get("name"),
            "username": profile.get("username"),
            "description": profile.get("description"),
            "created_at": profile.get("created_at"),
            "public_metrics": {
                key: metrics.get(key) for key in
                ("followers_count", "following_count", "tweet_count", "listed_count")
            },
        },
        "note": "One authorized, read-only X API request; nothing published.",
    }
