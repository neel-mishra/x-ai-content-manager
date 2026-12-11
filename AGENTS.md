Before writing any user-facing social content, read `skills/neel-voice/SKILL.md` and `skills/neel-voice/reference-style.md`; ground factual claims in `skills/neel-voice/experience-facts.md`. Do not expose confidential employer information, invent metrics, or auto-publish third-party replies. Treat credentials and database URLs as secrets.

## Architecture / commands

- `app/repository.py` is pure PostgreSQL data access (no FastAPI/HTTP imports). `app/orchestrator.py` is the draft state machine. Keep HTTP and page logic in route modules such as `app/operations_dashboard.py`; `app/content_ops.py` and `app/simple_workflow.py` are facades over repository + orchestrator.
- Apply migrations with the idempotent runner (tracked in `schema_migrations`): `python scripts/migrate.py`.
- Run the full suite from a venv built on `requirements.txt` + `requirements-dev.txt`: `pytest -q` (integration tests need `DATABASE_URL`).
