"""Tests for X API resilience, idempotency guard, cost estimation, and discovery cursors."""
from __future__ import annotations

import json
import os
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import httpx
import psycopg
import pytest
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient

from app import discovery, x_api_repo, x_oauth
from app.main import app
from app.x_oauth import (
    PLAIN_POST_COST_USD,
    URL_POST_COST_USD,
    DuplicatePublishError,
    PublishDisabledError,
    XRateLimitError,
    XUnauthorizedError,
    compute_backoff_delay,
    estimate_post_cost_usd,
    guarded_publish_post,
    parse_rate_limit_headers,
    request_with_resilience,
)


def _db_url() -> str | None:
    return os.getenv("DATABASE_URL")


# ---------------------------------------------------------------------------
# Cost estimation & rate-limit header parsing (pure unit tests)
# ---------------------------------------------------------------------------

def test_estimate_post_cost_usd_flags_urls_vs_plain():
    assert estimate_post_cost_usd("Deterministic state machines prevent duplicate posts.") == PLAIN_POST_COST_USD
    assert estimate_post_cost_usd("We shipped v1.2 yesterday with zero regressions.") == PLAIN_POST_COST_USD
    assert estimate_post_cost_usd("") == PLAIN_POST_COST_USD
    assert estimate_post_cost_usd(None) == PLAIN_POST_COST_USD

    assert estimate_post_cost_usd("Read the write-up: https://example.com/post") == URL_POST_COST_USD
    assert estimate_post_cost_usd("Details at http://example.org/docs?a=1") == URL_POST_COST_USD
    assert estimate_post_cost_usd("See www.example.com for benchmarks") == URL_POST_COST_USD
    assert estimate_post_cost_usd("Thread link t.co/abc123") == URL_POST_COST_USD


def test_parse_rate_limit_headers_defensive():
    info = parse_rate_limit_headers({
        "X-Rate-Limit-Remaining": "42",
        "x-rate-limit-reset": "1700000000",
        "Retry-After": "2.5",
    })
    assert info.remaining == 42
    assert info.reset_epoch == 1700000000
    assert info.reset_at == datetime.fromtimestamp(1700000000, tz=timezone.utc)
    assert info.retry_after_seconds == 2.5

    empty = parse_rate_limit_headers(None)
    assert empty.remaining is None
    assert empty.reset_epoch is None
    assert empty.reset_at is None
    assert empty.retry_after_seconds is None

    malformed = parse_rate_limit_headers({
        "x-rate-limit-remaining": "not-an-int",
        "x-rate-limit-reset": "99999999999999999999",
        "retry-after": "NaN",
    })
    assert malformed.remaining is None
    assert malformed.reset_epoch == 99999999999999999999
    assert malformed.reset_at is None
    assert malformed.retry_after_seconds is None

    negative = parse_rate_limit_headers({
        "x-rate-limit-remaining": "-5",
        "x-rate-limit-reset": "-1",
        "retry-after": "-3",
    })
    assert negative.remaining is None
    assert negative.reset_epoch is None
    assert negative.retry_after_seconds is None


# ---------------------------------------------------------------------------
# 401 token refresh & 429 backoff with mocked httpx responses
# ---------------------------------------------------------------------------

def test_request_with_resilience_401_single_token_refresh():
    seen_auth: list[str | None] = []
    refresh_calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        seen_auth.append(request.headers.get("Authorization"))
        if len(seen_auth) == 1:
            return httpx.Response(401, json={"title": "Unauthorized"})
        return httpx.Response(
            200,
            headers={"x-rate-limit-remaining": "14", "x-rate-limit-reset": "1700000100"},
            json={"data": {"id": "123"}},
        )

    def refresh_fn() -> str:
        nonlocal refresh_calls
        refresh_calls += 1
        return "fresh-token-2"

    transport = httpx.MockTransport(handler)
    with httpx.Client(transport=transport) as client:
        resp, rate_limit = request_with_resilience(
            client,
            "GET",
            "https://api.x.com/2/users/me",
            access_token="stale-token-1",
            refresh_fn=refresh_fn,
        )

    assert resp.status_code == 200
    assert resp.json() == {"data": {"id": "123"}}
    assert refresh_calls == 1
    assert seen_auth == ["Bearer stale-token-1", "Bearer fresh-token-2"]
    assert rate_limit.remaining == 14
    assert rate_limit.reset_epoch == 1700000100


def test_request_with_resilience_401_does_not_loop_if_refresh_still_401():
    refresh_calls = 0

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"title": "Unauthorized"})

    def refresh_fn() -> str:
        nonlocal refresh_calls
        refresh_calls += 1
        return f"token-{refresh_calls}"

    transport = httpx.MockTransport(handler)
    with httpx.Client(transport=transport) as client:
        with pytest.raises(XUnauthorizedError):
            request_with_resilience(
                client,
                "GET",
                "https://api.x.com/2/users/me",
                access_token="initial-token",
                refresh_fn=refresh_fn,
            )

    assert refresh_calls == 1


def test_request_with_resilience_429_bounded_exponential_backoff_with_jitter():
    attempts = 0
    sleeps: list[float] = []
    usage_events: list[tuple[str, int | None, float, dict]] = []

    def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        if attempts <= 2:
            return httpx.Response(
                429,
                headers={"x-rate-limit-remaining": "0", "x-rate-limit-reset": "1700000200"},
                json={"title": "Too Many Requests"},
            )
        return httpx.Response(
            200,
            headers={"x-rate-limit-remaining": "9", "x-rate-limit-reset": "1700000200"},
            json={"data": []},
        )

    jitter_seq = iter([0.4, 0.8])
    transport = httpx.MockTransport(handler)
    with httpx.Client(transport=transport) as client:
        resp, rate_limit = request_with_resilience(
            client,
            "GET",
            "https://api.x.com/2/tweets/search/recent",
            access_token="valid-token",
            max_retries=3,
            base_delay=1.0,
            max_delay=5.0,
            sleep_fn=sleeps.append,
            random_fn=lambda: next(jitter_seq),
            usage_logger=lambda ep, st, cost, meta: usage_events.append((ep, st, cost, meta)),
        )

    assert resp.status_code == 200
    assert attempts == 3
    assert rate_limit.remaining == 9
    # Attempt 0: 1.0 + 0.4 * 0.25 = 1.1; Attempt 1: 2.0 + 0.8 * 0.5 = 2.4
    assert sleeps == pytest.approx([1.1, 2.4])
    assert all(0.0 <= d <= 5.0 for d in sleeps)
    assert [ev[1] for ev in usage_events] == [429, 429, 200]


def test_request_with_resilience_429_exhausted_raises_rate_limit_error():
    sleeps: list[float] = []

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            429,
            headers={"x-rate-limit-remaining": "0", "x-rate-limit-reset": "1700000999", "retry-after": "600"},
        )

    transport = httpx.MockTransport(handler)
    with httpx.Client(transport=transport) as client:
        with pytest.raises(XRateLimitError) as exc_info:
            request_with_resilience(
                client,
                "GET",
                "https://api.x.com/2/users/me",
                access_token="valid-token",
                max_retries=2,
                base_delay=1.0,
                max_delay=4.0,
                sleep_fn=sleeps.append,
                random_fn=lambda: 0.5,
            )

    assert exc_info.value.attempts == 3
    assert exc_info.value.rate_limit is not None
    assert exc_info.value.rate_limit.remaining == 0
    # Retry-After: 600 must still be capped at max_delay=4.0.
    assert sleeps == [4.0, 4.0]


def test_request_with_resilience_429_usage_capped_fails_fast_without_retry():
    sleeps: list[float] = []
    calls = {"n": 0}

    def handler(_request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        return httpx.Response(
            429,
            json={
                "type": "https://api.x.com/2/problems/usage-capped",
                "title": "Usage cap exceeded",
                "detail": "Your monthly usage cap has been reached.",
            },
        )

    transport = httpx.MockTransport(handler)
    with httpx.Client(transport=transport) as client:
        with pytest.raises(XRateLimitError) as exc_info:
            request_with_resilience(
                client,
                "POST",
                "https://api.x.com/2/tweets",
                access_token="valid-token",
                max_retries=5,
                base_delay=1.0,
                max_delay=8.0,
                sleep_fn=sleeps.append,
                random_fn=lambda: 0.5,
            )

    # Fail fast: one request, no backoff sleeps, reported on the first attempt.
    assert calls["n"] == 1
    assert sleeps == []
    assert exc_info.value.attempts == 1


def test_compute_backoff_delay_bounds_and_jitter():
    d_low = compute_backoff_delay(2, base_delay=1.0, max_delay=10.0, random_fn=lambda: 0.0)
    d_high = compute_backoff_delay(2, base_delay=1.0, max_delay=10.0, random_fn=lambda: 1.0)
    assert d_low == pytest.approx(4.0)
    assert d_high == pytest.approx(5.0)
    assert compute_backoff_delay(10, base_delay=1.0, max_delay=10.0, random_fn=lambda: 1.0) == 10.0


# ---------------------------------------------------------------------------
# Guarded publish refusal contract (NO live X dispatcher)
# ---------------------------------------------------------------------------

def test_guarded_publish_post_refuses_in_memory_flags():
    called = 0

    def mock_dispatch(_body: str, _key: str) -> str:
        nonlocal called
        called += 1
        return "999"

    with pytest.raises(DuplicatePublishError) as exc_existing:
        guarded_publish_post(
            publish_idempotency_key="key-1",
            body="Test post",
            existing_x_post_id="123456",
            dispatch_fn=mock_dispatch,
        )
    assert exc_existing.value.reason == "x_post_id_exists"
    assert exc_existing.value.x_post_id == "123456"

    with pytest.raises(DuplicatePublishError) as exc_flight:
        guarded_publish_post(
            publish_idempotency_key="key-2",
            body="Test post",
            publish_in_flight=True,
            dispatch_fn=mock_dispatch,
        )
    assert exc_flight.value.reason == "publish_in_flight"
    assert called == 0


@pytest.mark.skipif(not _db_url(), reason="DATABASE_URL not set")
def test_guarded_publish_post_db_idempotency_and_no_live_dispatcher():
    with x_api_repo.transaction() as conn:
        idea_id = conn.execute(
            "INSERT INTO ideas (title, summary, status) VALUES ('Guard Idea', 'Summary', 'new') RETURNING id"
        ).fetchone()["id"]
        draft_id = conn.execute(
            "INSERT INTO drafts (idea_id, kind, body, version, status) "
            "VALUES (%s, 'post', 'Approved post with link https://example.com/x', 1, 'approved') "
            "RETURNING id",
            (idea_id,),
        ).fetchone()["id"]
        other_draft_id = conn.execute(
            "INSERT INTO drafts (idea_id, kind, body, version, status) "
            "VALUES (%s, 'post', 'Plain approved post without links.', 1, 'approved') "
            "RETURNING id",
            (idea_id,),
        ).fetchone()["id"]

    key_1 = f"pub-{uuid.uuid4()}"
    key_2 = f"pub-{uuid.uuid4()}"
    dispatch_calls: list[tuple[str, str]] = []

    def mock_dispatch(body: str, idem_key: str) -> str:
        dispatch_calls.append((body, idem_key))
        return "tweet-id-1001"

    try:
        # Without a dispatcher, PublishDisabledError is raised and draft is NOT left in-flight.
        with pytest.raises(PublishDisabledError):
            guarded_publish_post(
                publish_idempotency_key=f"disabled-{uuid.uuid4()}",
                body="Plain post",
                draft_id=draft_id,
                dispatch_fn=None,
            )

        with x_api_repo.get_connection() as conn:
            row = conn.execute(
                "SELECT publish_in_flight, publish_idempotency_key, x_post_id FROM drafts WHERE id = %s",
                (draft_id,),
            ).fetchone()
            assert row["publish_in_flight"] is False
            assert row["publish_idempotency_key"] is None
            assert row["x_post_id"] is None

        # First guarded publish with mock dispatcher succeeds and persists x_post_id + cost log.
        result = guarded_publish_post(
            publish_idempotency_key=key_1,
            body="Approved post with link https://example.com/x",
            draft_id=draft_id,
            dispatch_fn=mock_dispatch,
        )
        assert result["status"] == "published"
        assert result["x_post_id"] == "tweet-id-1001"
        assert result["estimated_cost_usd"] == URL_POST_COST_USD
        assert len(dispatch_calls) == 1

        # Second publish on the same draft (even with a fresh key) must refuse!
        with pytest.raises(DuplicatePublishError) as exc_dup:
            guarded_publish_post(
                publish_idempotency_key=key_2,
                body="Approved post with link https://example.com/x",
                draft_id=draft_id,
                dispatch_fn=mock_dispatch,
            )
        assert exc_dup.value.reason == "x_post_id_exists"
        assert exc_dup.value.x_post_id == "tweet-id-1001"
        assert len(dispatch_calls) == 1

        # Reusing the same publish_idempotency_key on another draft must also refuse!
        with pytest.raises(DuplicatePublishError):
            guarded_publish_post(
                publish_idempotency_key=key_1,
                body="Plain approved post without links.",
                draft_id=other_draft_id,
                dispatch_fn=mock_dispatch,
            )
        assert len(dispatch_calls) == 1

        # Simulate an in-flight publish on other_draft_id and verify refusal.
        with x_api_repo.transaction() as conn:
            conn.execute(
                "UPDATE drafts SET publish_in_flight = TRUE WHERE id = %s",
                (other_draft_id,),
            )
        with pytest.raises(DuplicatePublishError) as exc_flight:
            guarded_publish_post(
                publish_idempotency_key=key_2,
                body="Plain approved post without links.",
                draft_id=other_draft_id,
                dispatch_fn=mock_dispatch,
            )
        assert exc_flight.value.reason == "publish_in_flight"
        assert len(dispatch_calls) == 1

        # Verify usage log recorded the URL post cost ($0.20).
        with x_api_repo.get_connection() as conn:
            log_row = conn.execute(
                "SELECT endpoint, status, cost_usd, meta FROM x_api_usage_log "
                "WHERE meta->>'publish_idempotency_key' = %s",
                (key_1,),
            ).fetchone()
            assert log_row is not None
            assert log_row["endpoint"] == "/2/tweets"
            assert log_row["status"] == 201
            assert log_row["cost_usd"] == Decimal("0.200000")
    finally:
        with x_api_repo.transaction() as conn:
            conn.execute("DELETE FROM x_api_usage_log WHERE meta->>'publish_idempotency_key' = %s", (key_1,))
            conn.execute("DELETE FROM drafts WHERE id IN (%s, %s)", (draft_id, other_draft_id))
            conn.execute("DELETE FROM ideas WHERE id = %s", (idea_id,))


# ---------------------------------------------------------------------------
# Discovery since_id cursor persistence & endpoint integration
# ---------------------------------------------------------------------------

@pytest.mark.skipif(not _db_url(), reason="DATABASE_URL not set")
def test_discovery_persists_and_passes_since_id_cursor():
    source_key = f"test-cursor-{uuid.uuid4()}"
    post_ids = [f"90000000000000000{i}" for i in (1, 2, 3)]
    seen_since_ids: list[str | None] = []
    call_num = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal call_num
        call_num += 1
        seen_since_ids.append(request.url.params.get("since_id"))
        if call_num == 1:
            return httpx.Response(
                200,
                headers={"x-rate-limit-remaining": "179"},
                json={
                    "data": [
                        {"id": post_ids[1], "author_id": "u1", "text": "Second post", "created_at": "2026-01-01T00:02:00Z"},
                        {"id": post_ids[0], "author_id": "u1", "text": "First post", "created_at": "2026-01-01T00:01:00Z"},
                    ],
                    "includes": {"users": [{"id": "u1", "username": "alice"}]},
                    "meta": {"newest_id": post_ids[1]},
                },
            )
        if call_num == 2:
            return httpx.Response(
                200,
                headers={"x-rate-limit-remaining": "178"},
                json={
                    "data": [
                        {"id": post_ids[2], "author_id": "u2", "text": "Third post", "created_at": "2026-01-01T00:03:00Z"},
                    ],
                    "includes": {"users": [{"id": "u2", "username": "bob"}]},
                    "meta": {"newest_id": post_ids[2]},
                },
            )
        return httpx.Response(
            200,
            headers={"x-rate-limit-remaining": "177"},
            json={"data": [], "meta": {"result_count": 0}},
        )

    transport = httpx.MockTransport(handler)
    try:
        with httpx.Client(transport=transport) as client:
            res1 = discovery.discover_with_cursor(
                access_token="token-abc",
                query="test cursor query",
                source_key=source_key,
                client=client,
            )
            res2 = discovery.discover_with_cursor(
                access_token="token-abc",
                query="test cursor query",
                source_key=source_key,
                client=client,
            )
            res3 = discovery.discover_with_cursor(
                access_token="token-abc",
                query="test cursor query",
                source_key=source_key,
                client=client,
            )

        assert seen_since_ids == [None, post_ids[1], post_ids[2]]
        assert res1["newly_saved"] == 2
        assert res1["newest_id"] == post_ids[1]
        assert res2["since_id"] == post_ids[1]
        assert res2["newly_saved"] == 1
        assert res2["newest_id"] == post_ids[2]
        assert res3["since_id"] == post_ids[2]
        assert res3["newly_saved"] == 0
        assert res3["newest_id"] == post_ids[2]
        assert x_api_repo.get_discovery_cursor(source_key) == post_ids[2]
    finally:
        with x_api_repo.transaction() as conn:
            conn.execute("DELETE FROM source_posts WHERE x_post_id = ANY(%s)", (post_ids,))
            conn.execute("DELETE FROM discovery_cursors WHERE source_key = %s", (source_key,))
            conn.execute("DELETE FROM x_api_usage_log WHERE endpoint = '/2/tweets/search/recent'")


@pytest.mark.skipif(not _db_url(), reason="DATABASE_URL not set")
def test_profile_read_endpoint_handles_401_refresh_and_429_backoff(monkeypatch):
    fernet_key = Fernet.generate_key().decode()
    admin_key = "test-admin-key-x-oauth"
    cipher = Fernet(fernet_key.encode())
    monkeypatch.setenv("X_CLIENT_ID", "cid")
    monkeypatch.setenv("X_CLIENT_SECRET", "csecret")
    monkeypatch.setenv("X_REDIRECT_URI", "https://example.com/callback")
    monkeypatch.setenv("X_TOKEN_ENCRYPTION_KEY", fernet_key)
    monkeypatch.setenv("X_ADMIN_KEY", admin_key)
    monkeypatch.setattr(x_oauth.time, "sleep", lambda _s: None)

    test_user_id = f"user-{uuid.uuid4().hex[:8]}"
    future_expiry = datetime.now(timezone.utc) + timedelta(hours=1)
    with x_api_repo.transaction() as conn:
        conn.execute("DELETE FROM x_oauth_credentials WHERE lower(username) = %s", (x_oauth.EXPECTED_USERNAME,))
        conn.execute(
            "INSERT INTO x_oauth_credentials "
            "(x_user_id, username, access_token_encrypted, refresh_token_encrypted, access_expires_at, scopes) "
            "VALUES (%s, %s, %s, %s, %s, %s)",
            (
                test_user_id,
                x_oauth.EXPECTED_USERNAME,
                cipher.encrypt(b"old-access").decode(),
                cipher.encrypt(b"old-refresh").decode(),
                future_expiry,
                x_oauth.SCOPES,
            ),
        )

    sequence = ["401", "429", "200"]

    def handler(request: httpx.Request) -> httpx.Response:
        if str(request.url) == x_oauth.TOKEN_URL:
            return httpx.Response(
                200,
                json={
                    "access_token": "refreshed-access",
                    "refresh_token": "rotated-refresh",
                    "expires_in": 7200,
                },
            )
        step = sequence.pop(0)
        if step == "401":
            return httpx.Response(401, json={"title": "Unauthorized"})
        if step == "429":
            return httpx.Response(429, headers={"x-rate-limit-remaining": "0"}, json={"title": "Too Many Requests"})
        assert request.headers.get("Authorization") == "Bearer refreshed-access"
        return httpx.Response(
            200,
            headers={"x-rate-limit-remaining": "25"},
            json={
                "data": {
                    "id": test_user_id,
                    "username": x_oauth.EXPECTED_USERNAME,
                    "name": "Neel",
                    "description": "Builder",
                    "created_at": "2020-01-01T00:00:00Z",
                    "public_metrics": {"followers_count": 10, "following_count": 5, "tweet_count": 2, "listed_count": 1},
                }
            },
        )

    transport = httpx.MockTransport(handler)
    real_client_cls = httpx.Client

    def mock_client_factory(*args, **kwargs):
        kwargs["transport"] = transport
        return real_client_cls(*args, **kwargs)

    monkeypatch.setattr(x_oauth.httpx, "Client", mock_client_factory)

    try:
        client = TestClient(app)
        resp = client.post("/api/x/profile/read", headers={"X-Admin-Key": admin_key})
        assert resp.status_code == 200
        assert resp.json()["status"] == "ok"
        assert sequence == []

        with x_api_repo.get_connection() as conn:
            cred = conn.execute(
                "SELECT access_token_encrypted, refresh_token_encrypted FROM x_oauth_credentials WHERE x_user_id = %s",
                (test_user_id,),
            ).fetchone()
            assert cipher.decrypt(cred["access_token_encrypted"].encode()).decode() == "refreshed-access"
            assert cipher.decrypt(cred["refresh_token_encrypted"].encode()).decode() == "rotated-refresh"
    finally:
        with x_api_repo.transaction() as conn:
            conn.execute("DELETE FROM x_oauth_credentials WHERE x_user_id = %s", (test_user_id,))
            conn.execute("DELETE FROM x_api_usage_log WHERE endpoint = '/2/users/me'")


@pytest.mark.skipif(not _db_url(), reason="DATABASE_URL not set")
def test_migration_013_schema_and_scheduled_posts_guard():
    with x_api_repo.get_connection() as conn:
        cols = {}
        for tbl in ("drafts", "scheduled_posts", "discovery_cursors", "x_api_usage_log"):
            rows = conn.execute(
                "SELECT column_name FROM information_schema.columns "
                "WHERE table_schema = 'public' AND table_name = %s",
                (tbl,),
            ).fetchall()
            cols[tbl] = {r["column_name"] for r in rows}

    assert {"publish_idempotency_key", "x_post_id", "publish_in_flight"}.issubset(cols["drafts"])
    assert {"idempotency_key", "publish_idempotency_key", "x_post_id"}.issubset(cols["scheduled_posts"])
    assert {"source_key", "since_id", "updated_at"}.issubset(cols["discovery_cursors"])
    assert {"id", "endpoint", "status", "cost_usd", "meta", "created_at"}.issubset(cols["x_api_usage_log"])

    with x_api_repo.transaction() as conn:
        idea_id = conn.execute(
            "INSERT INTO ideas (title, summary, status) VALUES ('Sched Guard', 'Summary', 'new') RETURNING id"
        ).fetchone()["id"]
        draft_id = conn.execute(
            "INSERT INTO drafts (idea_id, kind, body, version, status) "
            "VALUES (%s, 'post', 'Scheduled plain post.', 1, 'scheduled') RETURNING id",
            (idea_id,),
        ).fetchone()["id"]
        approval_id = conn.execute(
            "INSERT INTO approvals (draft_id, draft_version, body_sha256, decision, reviewer) "
            "VALUES (%s, 1, 'deadbeef', 'approved', 'owner') RETURNING id",
            (draft_id,),
        ).fetchone()["id"]
        sched_id = conn.execute(
            "INSERT INTO scheduled_posts (approval_id, scheduled_at, status) "
            "VALUES (%s, now() + interval '1 hour', 'queued') RETURNING id",
            (approval_id,),
        ).fetchone()["id"]

    calls = 0

    def failing_dispatch(_body: str, _key: str) -> str:
        raise RuntimeError("transient upstream failure")

    def ok_dispatch(_body: str, _key: str) -> dict[str, str]:
        nonlocal calls
        calls += 1
        return {"x_post_id": "sched-x-9001"}

    pub_key = f"sched-pub-{uuid.uuid4()}"
    try:
        # Failure during dispatch releases the in-flight processing state.
        with pytest.raises(RuntimeError, match="transient upstream failure"):
            guarded_publish_post(
                publish_idempotency_key=f"fail-{uuid.uuid4()}",
                body="Scheduled plain post.",
                scheduled_post_id=sched_id,
                dispatch_fn=failing_dispatch,
            )

        with x_api_repo.get_connection() as conn:
            row = conn.execute(
                "SELECT status, publish_idempotency_key, x_post_id FROM scheduled_posts WHERE id = %s",
                (sched_id,),
            ).fetchone()
            assert row["status"] == "failed"
            assert row["publish_idempotency_key"] is None
            assert row["x_post_id"] is None

        # First publish succeeds and records plain cost ($0.015).
        res = guarded_publish_post(
            publish_idempotency_key=pub_key,
            body="Scheduled plain post.",
            scheduled_post_id=sched_id,
            dispatch_fn=ok_dispatch,
        )
        assert res["x_post_id"] == "sched-x-9001"
        assert res["estimated_cost_usd"] == PLAIN_POST_COST_USD
        assert calls == 1

        # Second publish refuses immediately.
        with pytest.raises(DuplicatePublishError) as exc_dup:
            guarded_publish_post(
                publish_idempotency_key=f"retry-{uuid.uuid4()}",
                body="Scheduled plain post.",
                scheduled_post_id=sched_id,
                dispatch_fn=ok_dispatch,
            )
        assert exc_dup.value.reason == "x_post_id_exists"
        assert calls == 1
    finally:
        with x_api_repo.transaction() as conn:
            conn.execute("DELETE FROM x_api_usage_log WHERE meta->>'publish_idempotency_key' = %s", (pub_key,))
            conn.execute("DELETE FROM scheduled_posts WHERE id = %s", (sched_id,))
            conn.execute("DELETE FROM approvals WHERE id = %s", (approval_id,))
            conn.execute("DELETE FROM drafts WHERE id = %s", (draft_id,))
            conn.execute("DELETE FROM ideas WHERE id = %s", (idea_id,))


@pytest.mark.skipif(not _db_url(), reason="DATABASE_URL not set")
def test_discover_endpoint_persists_cursor_and_passes_since_id(monkeypatch):
    fernet_key = Fernet.generate_key().decode()
    admin_key = "test-admin-key-discover"
    cipher = Fernet(fernet_key.encode())
    monkeypatch.setenv("X_CLIENT_ID", "cid")
    monkeypatch.setenv("X_CLIENT_SECRET", "csecret")
    monkeypatch.setenv("X_REDIRECT_URI", "https://example.com/callback")
    monkeypatch.setenv("X_TOKEN_ENCRYPTION_KEY", fernet_key)
    monkeypatch.setenv("X_ADMIN_KEY", admin_key)

    test_user_id = f"user-{uuid.uuid4().hex[:8]}"
    future_expiry = datetime.now(timezone.utc) + timedelta(hours=1)
    source_key = discovery.source_key_for_query(discovery.QUERY)
    post_id_1 = "910000000000000001"
    seen_since_ids: list[str | None] = []

    with x_api_repo.transaction() as conn:
        conn.execute("DELETE FROM discovery_cursors WHERE source_key = %s", (source_key,))
        conn.execute("DELETE FROM source_posts WHERE x_post_id = %s", (post_id_1,))
        conn.execute("DELETE FROM x_oauth_credentials WHERE lower(username) = %s", (x_oauth.EXPECTED_USERNAME,))
        conn.execute(
            "INSERT INTO x_oauth_credentials "
            "(x_user_id, username, access_token_encrypted, refresh_token_encrypted, access_expires_at, scopes) "
            "VALUES (%s, %s, %s, %s, %s, %s)",
            (
                test_user_id,
                x_oauth.EXPECTED_USERNAME,
                cipher.encrypt(b"valid-access").decode(),
                cipher.encrypt(b"valid-refresh").decode(),
                future_expiry,
                x_oauth.SCOPES,
            ),
        )

    def handler(request: httpx.Request) -> httpx.Response:
        since_val = request.url.params.get("since_id")
        seen_since_ids.append(since_val)
        if since_val is None:
            return httpx.Response(
                200,
                json={
                    "data": [{"id": post_id_1, "author_id": "u9", "text": "Agent eval post", "created_at": "2026-01-01T00:00:00Z"}],
                    "includes": {"users": [{"id": "u9", "username": "eve"}]},
                    "meta": {"newest_id": post_id_1},
                },
            )
        return httpx.Response(200, json={"data": [], "meta": {"result_count": 0}})

    transport = httpx.MockTransport(handler)
    real_client_cls = httpx.Client

    def mock_client_factory(*args, **kwargs):
        kwargs["transport"] = transport
        return real_client_cls(*args, **kwargs)

    monkeypatch.setattr(discovery.httpx, "Client", mock_client_factory)

    try:
        client = TestClient(app)
        r1 = client.post("/api/research/discover", headers={"X-Admin-Key": admin_key})
        assert r1.status_code == 200
        assert r1.json()["newly_saved"] == 1
        assert r1.json()["newest_id"] == post_id_1

        r2 = client.post("/api/research/discover", headers={"X-Admin-Key": admin_key})
        assert r2.status_code == 200
        assert r2.json()["newly_saved"] == 0
        assert r2.json()["since_id"] == post_id_1
        assert seen_since_ids == [None, post_id_1]
    finally:
        with x_api_repo.transaction() as conn:
            conn.execute("DELETE FROM x_oauth_credentials WHERE x_user_id = %s", (test_user_id,))
            conn.execute("DELETE FROM discovery_cursors WHERE source_key = %s", (source_key,))
            conn.execute("DELETE FROM source_posts WHERE x_post_id = %s", (post_id_1,))
            conn.execute("DELETE FROM x_api_usage_log WHERE endpoint = '/2/tweets/search/recent'")
