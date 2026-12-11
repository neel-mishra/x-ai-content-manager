"""Mocked pipeline tests for generation, deterministic gating, voice critic, and critic_feedback."""
from __future__ import annotations

import json
import os
import uuid

import httpx
import pytest
from fastapi.testclient import TestClient

from app import repository, voice_critic
from app.generation import OutputValidationError, parse_draft_response
from app.main import app
from app.style_checks import check_style, passes_deterministic_gate

ADMIN_KEY = "test-admin-key-wave2a"


def _db_url() -> str | None:
    return os.getenv("DATABASE_URL")


def _headers() -> dict[str, str]:
    return {"X-Admin-Key": ADMIN_KEY}


def _chat_completion_json(content: str) -> dict:
    return {"choices": [{"message": {"content": content}, "finish_reason": "stop"}]}


class _FakeResponse:
    def __init__(self, status_code: int, payload: dict):
        self.status_code = status_code
        self._payload = payload
        self.request = httpx.Request("POST", "https://opencode.ai/inference/go/openai/v1/chat/completions")

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise httpx.HTTPStatusError(
                f"HTTP {self.status_code}",
                request=self.request,
                response=httpx.Response(self.status_code, request=self.request),
            )

    def json(self) -> dict:
        return self._payload


def _install_fake_httpx(monkeypatch, handler):
    """Monkeypatch httpx.Client everywhere so zero live HTTP calls can happen."""
    calls: list[dict] = []

    class FakeClient:
        def __init__(self, *args, **kwargs):
            self.kwargs = kwargs

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

        def post(self, url, headers=None, json=None):
            record = {"url": url, "headers": headers or {}, "json": json or {}}
            calls.append(record)
            return handler(record)

    monkeypatch.setattr(httpx, "Client", FakeClient)
    return calls


def _seed_approved_idea() -> tuple[str, int]:
    unique = uuid.uuid4().hex[:12]
    source_post_id = f"gen_src_{unique}"
    with repository.get_connection() as conn:
        conn.execute(
            "INSERT INTO source_posts (x_post_id, author_handle, body, source_query, post_url) "
            "VALUES (%s, 'operator_src', 'Source post explaining evaluation vs label drift.', "
            "'evals', 'https://x.com/i/status/999')",
            (source_post_id,),
        )
        ei_id = conn.execute(
            "INSERT INTO editorial_ideas (source_post_id, title, core_insight, operator_angle, "
            "evidence_status, approval_status, privacy_review_required) "
            "VALUES (%s, %s, 'Separate model error from label drift.', "
            "'Audit label policies before retraining.', 'verified', 'approved', FALSE) "
            "RETURNING id",
            (source_post_id, f"Wave2A Idea {unique}"),
        ).fetchone()["id"]
        conn.commit()
    return source_post_id, ei_id


def _cleanup_idea(source_post_id: str, ei_id: int) -> None:
    with repository.get_connection() as conn:
        gen = conn.execute(
            "SELECT draft_id FROM editorial_generations WHERE editorial_idea_id = %s",
            (ei_id,),
        ).fetchone()
        draft_id = gen["draft_id"] if gen else None
        internal_idea_id = None
        if draft_id:
            draft = conn.execute("SELECT idea_id FROM drafts WHERE id = %s", (draft_id,)).fetchone()
            internal_idea_id = draft["idea_id"] if draft else None
            conn.execute("DELETE FROM critic_feedback WHERE draft_id = %s", (draft_id,))
            conn.execute("DELETE FROM voice_critiques WHERE draft_id = %s", (draft_id,))
            conn.execute("DELETE FROM approvals WHERE draft_id = %s", (draft_id,))
        conn.execute("DELETE FROM editorial_generations WHERE editorial_idea_id = %s", (ei_id,))
        if draft_id:
            conn.execute("DELETE FROM drafts WHERE id = %s", (draft_id,))
        if internal_idea_id:
            conn.execute("DELETE FROM ideas WHERE id = %s", (internal_idea_id,))
        conn.execute("DELETE FROM editorial_ideas WHERE id = %s", (ei_id,))
        conn.execute("DELETE FROM source_posts WHERE x_post_id = %s", (source_post_id,))
        conn.commit()


def _is_critic_call(call: dict) -> bool:
    session = call["headers"].get("x-opencode-session", "")
    messages = call["json"].get("messages", [])
    system = messages[0].get("content", "") if messages else ""
    return "independent editorial critic" in system or ":critic:" in session


@pytest.fixture()
def client(monkeypatch):
    monkeypatch.setenv("X_ADMIN_KEY", ADMIN_KEY)
    monkeypatch.setenv("OPENCODE_API_KEY", "test-opencode-key")
    monkeypatch.delenv("LLM_PROVIDER", raising=False)
    monkeypatch.delenv("GENERATION_MAX_ATTEMPTS", raising=False)
    monkeypatch.delenv("GENERATION_REPAIR_MAX_ATTEMPTS", raising=False)
    return TestClient(app)


# ---------------------------------------------------------------------------
# Pure unit tests (no DB required)
# ---------------------------------------------------------------------------

def test_parse_draft_response_structured_json_and_errors():
    fenced = 'Here is the JSON:\n```json\n{"post": "Audit labels before changing prompts.", "rationale": "Clear mechanism.", "factual_checks": [], "privacy_flags": []}\n```'
    post, rationale, checks, flags = parse_draft_response(_chat_completion_json(fenced))
    assert post == "Audit labels before changing prompts."
    assert rationale == "Clear mechanism."
    assert checks == []
    assert flags == []

    with pytest.raises(OutputValidationError) as exc_bad:
        parse_draft_response(_chat_completion_json("not json at all"))
    assert exc_bad.value.code == "no_json_object"

    with pytest.raises(OutputValidationError) as exc_missing:
        parse_draft_response(_chat_completion_json('{"rationale": "missing post"}'))
    assert exc_missing.value.code == "missing_post"


def test_deterministic_gate_rules_and_score_decoding():
    ok, report_ok = passes_deterministic_gate(
        "Before tuning prompts, audit label definitions so eval drift does not look like model failure.",
        "post",
    )
    assert ok is True
    assert report_ok["blocking"] == []

    bad_fence, report_fence = passes_deterministic_gate("```python\nprint('hi')\n```", "post")
    assert bad_fence is False
    assert any("code fences" in b for b in report_fence["blocking"])

    bad_hype = check_style("This game changer will skyrocket your pipeline.", "post")
    assert bad_hype["passes_mechanical_checks"] is False

    decoded = voice_critic._decode(
        json.dumps(
            {
                "verdict": "pass",
                "score": 0.88,
                "strengths": ["Concrete mechanism"],
                "issues": [],
                "suggested_revision": "Before tuning prompts, audit label definitions so eval drift does not look like model failure.",
                "explanation": "Matches operator voice.",
            }
        )
    )
    assert decoded["score"] == pytest.approx(0.88)

    fallback = voice_critic._decode(
        json.dumps(
            {
                "verdict": "revise",
                "strengths": ["Good topic"],
                "issues": ["Too abstract", "Needs mechanism"],
                "suggested_revision": "Before tuning prompts, audit label definitions so eval drift does not look like model failure.",
                "explanation": "Needs concrete trade-off.",
            }
        )
    )
    assert fallback["score"] == pytest.approx(0.3)


# ---------------------------------------------------------------------------
# End-to-end mocked pipeline tests with isolated Postgres DB
# ---------------------------------------------------------------------------

@pytest.mark.skipif(not _db_url(), reason="DATABASE_URL not set")
def test_generation_valid_pass_invokes_critic_and_persists_feedback(client: TestClient, monkeypatch):
    source_post_id, ei_id = _seed_approved_idea()
    valid_post = (
        "When eval accuracy drops, separate model regressions from label policy drift first: "
        "fixing the wrong layer wastes sprint capacity."
    )

    def handler(call: dict):
        if _is_critic_call(call):
            return _FakeResponse(
                200,
                _chat_completion_json(
                    json.dumps(
                        {
                            "verdict": "pass",
                            "score": 0.92,
                            "strengths": ["Clear operational mechanism"],
                            "issues": [],
                            "suggested_revision": valid_post,
                            "explanation": "Direct and grounded.",
                        }
                    )
                ),
            )
        return _FakeResponse(
            200,
            _chat_completion_json(
                json.dumps(
                    {
                        "post": valid_post,
                        "rationale": "Focuses on triage order.",
                        "factual_checks": [],
                        "privacy_flags": [],
                    }
                )
            ),
        )

    calls = _install_fake_httpx(monkeypatch, handler)
    try:
        resp = client.post("/api/editorial/generate", headers=_headers(), json={"idea_id": ei_id})
        assert resp.status_code == 200
        data = resp.json()
        assert data["post"] == valid_post
        assert data["repair_attempts"] == 0
        assert data["voice_critic_invoked"] is True
        assert data["critic"]["state"] == "completed"
        assert data["critic"]["verdict"] == "pass"
        assert data["critic"]["score"] == pytest.approx(0.92)
        assert data["critic"]["passed"] is True

        # Exactly 1 generation call + 1 critic call.
        assert len(calls) == 2
        assert sum(1 for c in calls if _is_critic_call(c)) == 1

        draft_id = uuid.UUID(data["draft_id"])
        with repository.get_connection() as conn:
            fb = conn.execute(
                "SELECT critic_score, critic_passed, human_decision, decided_at "
                "FROM critic_feedback WHERE draft_id = %s AND draft_version = 1",
                (draft_id,),
            ).fetchone()
            assert fb is not None
            assert float(fb["critic_score"]) == pytest.approx(0.92)
            assert fb["critic_passed"] is True
            assert fb["human_decision"] is None

        # Verify critic-to-approval correlation query works via Wave 1 helper.
        repository.record_human_decision(draft_id, 1, "approved")
        with repository.get_connection() as conn:
            corr = conn.execute(
                "SELECT critic_passed, human_decision, decided_at "
                "FROM critic_feedback WHERE draft_id = %s AND draft_version = 1",
                (draft_id,),
            ).fetchone()
            assert corr["critic_passed"] is True
            assert corr["human_decision"] == "approved"
            assert corr["decided_at"] is not None
    finally:
        _cleanup_idea(source_post_id, ei_id)


@pytest.mark.skipif(not _db_url(), reason="DATABASE_URL not set")
def test_overlength_repair_path_shortens_before_critic(client: TestClient, monkeypatch):
    source_post_id, ei_id = _seed_approved_idea()
    overlength_post = " ".join(["Evaluation telemetry requires clear policy baselines."] * 7)
    assert len(overlength_post) > 280
    repaired_post = (
        "Evaluation drops often stem from unversioned label policies, not model decay. "
        "Audit the rubric and handoffs before retraining."
    )
    assert len(repaired_post) <= 280

    gen_stage = {"count": 0}

    def handler(call: dict):
        if _is_critic_call(call):
            return _FakeResponse(
                200,
                _chat_completion_json(
                    json.dumps(
                        {
                            "verdict": "pass",
                            "score": 0.87,
                            "strengths": ["Concise operator framing"],
                            "issues": [],
                            "suggested_revision": repaired_post,
                            "explanation": "Shortened cleanly.",
                        }
                    )
                ),
            )
        gen_stage["count"] += 1
        if gen_stage["count"] == 1:
            return _FakeResponse(
                200,
                _chat_completion_json(
                    json.dumps(
                        {
                            "post": overlength_post,
                            "rationale": "Initial long draft.",
                            "factual_checks": [],
                            "privacy_flags": [],
                        }
                    )
                ),
            )
        # Verify the repair prompt includes the character count constraint.
        user_msg = call["json"]["messages"][1]["content"]
        assert "280" in user_msg
        return _FakeResponse(
            200,
            _chat_completion_json(
                json.dumps(
                    {
                        "post": repaired_post,
                        "rationale": "Shortened to fit 280-char limit.",
                        "factual_checks": [],
                        "privacy_flags": [],
                    }
                )
            ),
        )

    calls = _install_fake_httpx(monkeypatch, handler)
    try:
        resp = client.post("/api/editorial/generate", headers=_headers(), json={"idea_id": ei_id})
        assert resp.status_code == 200
        data = resp.json()
        assert data["post"] == repaired_post
        assert data["within_x_character_limit"] is True
        assert data["needs_length_edit"] is False
        assert data["repair_attempts"] == 1
        assert data["voice_critic_invoked"] is True
        assert data["critic"]["state"] == "completed"
        assert data["critic"]["score"] == pytest.approx(0.87)

        # 1 initial generation + 1 repair + 1 critic = 3 HTTP calls.
        assert len(calls) == 3
        assert sum(1 for c in calls if _is_critic_call(c)) == 1
    finally:
        _cleanup_idea(source_post_id, ei_id)


@pytest.mark.skipif(not _db_url(), reason="DATABASE_URL not set")
def test_deterministic_failure_skips_voice_critic_zero_invocations(
    client: TestClient, monkeypatch
):
    monkeypatch.setenv("GENERATION_REPAIR_MAX_ATTEMPTS", "2")
    source_post_id, ei_id = _seed_approved_idea()
    bad_em_dash_post = (
        "Evaluation metrics fail when teams skip rubric alignment — retraining only masks the bottleneck."
    )

    def handler(call: dict):
        if _is_critic_call(call):
            raise AssertionError("voice_critic LLM must never be invoked on deterministic failure")
        return _FakeResponse(
            200,
            _chat_completion_json(
                json.dumps(
                    {
                        "post": bad_em_dash_post,
                        "rationale": "Still has prohibited em dash.",
                        "factual_checks": [],
                        "privacy_flags": [],
                    }
                )
            ),
        )

    calls = _install_fake_httpx(monkeypatch, handler)
    critic_spy_calls: list[uuid.UUID] = []
    original_critique = voice_critic.critique_draft

    def spy_critique(draft_id):
        critic_spy_calls.append(draft_id)
        return original_critique(draft_id)

    monkeypatch.setattr(voice_critic, "critique_draft", spy_critique)

    try:
        resp = client.post("/api/editorial/generate", headers=_headers(), json={"idea_id": ei_id})
        assert resp.status_code == 200
        data = resp.json()
        assert data["repair_attempts"] == 2
        assert data["voice_critic_invoked"] is False
        assert data["critic"]["state"] == "skipped"
        assert data["critic"]["reason"] == "deterministic_style_check_failed"
        assert any("Em dash" in b for b in data["critic"]["blocking"])

        # 1 initial + 2 bounded repairs = 3 generation calls; 0 critic calls.
        assert len(calls) == 3
        assert sum(1 for c in calls if _is_critic_call(c)) == 0
        assert critic_spy_calls == []

        # Also verify direct voice-critique endpoint enforces the deterministic gate with 0 LLM calls.
        monkeypatch.setattr(voice_critic, "critique_draft", original_critique)
        draft_id = data["draft_id"]
        direct_resp = client.post(
            f"/api/dashboard/drafts/{draft_id}/voice-critique",
            headers=_headers(),
        )
        assert direct_resp.status_code == 409
        assert direct_resp.json()["detail"]["critic_skipped"] is True
        assert len(calls) == 3  # Still zero critic LLM calls.

        with repository.get_connection() as conn:
            fb = conn.execute(
                "SELECT 1 FROM critic_feedback WHERE draft_id = %s",
                (uuid.UUID(draft_id),),
            ).fetchone()
            assert fb is None
    finally:
        _cleanup_idea(source_post_id, ei_id)


@pytest.mark.skipif(not _db_url(), reason="DATABASE_URL not set")
def test_max_retry_exhaustion_configured_by_env(client: TestClient, monkeypatch):
    monkeypatch.setenv("GENERATION_MAX_ATTEMPTS", "2")
    source_post_id, ei_id = _seed_approved_idea()

    attempt_responses = [
        _FakeResponse(400, {"error": "bad request"}),
        _FakeResponse(200, _chat_completion_json("not valid json")),
    ]

    def handler(_call: dict):
        return attempt_responses.pop(0)

    calls = _install_fake_httpx(monkeypatch, handler)
    try:
        # Attempt 1: provider_http_400 -> 502, attempt_count = 1.
        r1 = client.post("/api/editorial/generate", headers=_headers(), json={"idea_id": ei_id})
        assert r1.status_code == 502
        assert len(calls) == 1

        # Attempt 2: invalid_model_output -> 502, attempt_count = 2.
        r2 = client.post("/api/editorial/generate", headers=_headers(), json={"idea_id": ei_id})
        assert r2.status_code == 502
        assert r2.json()["detail"]["reason"] == "no_json_object"
        assert len(calls) == 2

        # Attempt 3: GENERATION_MAX_ATTEMPTS=2 exhausted -> 409 with zero LLM calls.
        r3 = client.post("/api/editorial/generate", headers=_headers(), json={"idea_id": ei_id})
        assert r3.status_code == 409
        assert "exhausted" in r3.json()["detail"].lower()
        assert len(calls) == 2

        with repository.get_connection() as conn:
            row = conn.execute(
                "SELECT state, failure_category, attempt_count, draft_id "
                "FROM editorial_generations WHERE editorial_idea_id = %s",
                (ei_id,),
            ).fetchone()
            assert row["state"] == "failed"
            assert row["failure_category"] == "invalid_model_output"
            assert row["attempt_count"] == 2
            assert row["draft_id"] is None

        # Invalid GENERATION_MAX_ATTEMPTS fails closed with 503 and zero LLM calls.
        monkeypatch.setenv("GENERATION_MAX_ATTEMPTS", "0")
        r_bad_cfg = client.post("/api/editorial/generate", headers=_headers(), json={"idea_id": ei_id})
        assert r_bad_cfg.status_code == 503
        assert len(calls) == 2
    finally:
        _cleanup_idea(source_post_id, ei_id)


@pytest.mark.skipif(not _db_url(), reason="DATABASE_URL not set")
def test_default_retry_cap_preserves_four_attempts_when_unset(client: TestClient, monkeypatch):
    monkeypatch.delenv("GENERATION_MAX_ATTEMPTS", raising=False)
    source_post_id, ei_id = _seed_approved_idea()

    attempt_responses = [
        _FakeResponse(400, {"error": "bad request"}),
        _FakeResponse(200, _chat_completion_json("not valid json 1")),
        _FakeResponse(200, _chat_completion_json("not valid json 2")),
        _FakeResponse(200, _chat_completion_json("not valid json 3")),
    ]

    def handler(_call: dict):
        return attempt_responses.pop(0)

    calls = _install_fake_httpx(monkeypatch, handler)
    try:
        for expected_status in (502, 502, 502, 502):
            resp = client.post("/api/editorial/generate", headers=_headers(), json={"idea_id": ei_id})
            assert resp.status_code == expected_status

        # 5th attempt is exhausted with 0 additional LLM calls.
        r5 = client.post("/api/editorial/generate", headers=_headers(), json={"idea_id": ei_id})
        assert r5.status_code == 409
        assert len(calls) == 4
    finally:
        _cleanup_idea(source_post_id, ei_id)
