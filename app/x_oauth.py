"""X OAuth 2.0 PKCE onboarding for one owner account. No publishing actions."""
import base64
import hashlib
import os
import secrets
from datetime import datetime, timedelta, timezone
from urllib.parse import urlencode, urlparse

import httpx
import psycopg
from cryptography.fernet import Fernet, InvalidToken
from fastapi import APIRouter, Header, HTTPException, Query
from fastapi.responses import PlainTextResponse

router = APIRouter()
AUTH_URL = "https://x.com/i/oauth2/authorize"
TOKEN_URL = "https://api.x.com/2/oauth2/token"
ME_URL = "https://api.x.com/2/users/me"
SCOPES = "tweet.read tweet.write users.read offline.access"
EXPECTED_USERNAME = "neelmishh"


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
