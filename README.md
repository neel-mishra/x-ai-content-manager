# Neel AI Content Manager — Backend MVP

Private-by-default FastAPI + standard PostgreSQL workspace for @neelmishh. Works with Neon (free tier) or local Postgres. No Supabase dependency.

## Architecture

The backend keeps data access, state transitions, and HTTP concerns in separate modules so each can change without dragging the others along:

- `app/repository.py` — pure PostgreSQL data access. Opens connections with `dict_row`, records revisions, approvals, critic feedback, and usage rows. No FastAPI or HTTP imports.
- `app/orchestrator.py` — the draft state machine. Owns valid status transitions (`draft → review → approved/rejected`) and version-conflict handling.
- `app/content_ops.py` and `app/simple_workflow.py` — thin facades that compose repository and orchestrator calls into the one-step studio experience exposed to the browser.
- `app/operations_dashboard.py` — the single-page `GET /operations` studio, plus admin-gated read-only telemetry (`/api/ops/publish-cost`, `/api/ops/metrics`). It uses `app.x_oauth.estimate_post_cost_usd` to show a pre-publish link surcharge badge and summarizes critic outcomes against approval decisions. Nothing here publishes or schedules.

Migrations live in `sql/` and are applied by the idempotent runner in `scripts/migrate.py`.

## Included

- FastAPI API with `/health`, read-only draft endpoints, and the `/operations` studio
- PostgreSQL schema for ideas, drafts, revisions, approvals, critic feedback, scheduled posts, source accounts, and metrics
- Canonical voice skill in `skills/neel-voice`
- Optional Docker Compose for local PostgreSQL

## Setup

```sh
python3 -m venv .venv
. .venv/bin/activate
pip install -r requirements.txt -r requirements-dev.txt
```

Copy `.env.example` to `.env` (never commit `.env`) and set `DATABASE_URL`. For the admin-gated studio and telemetry endpoints, also set `X_ADMIN_KEY`.

## Database migrations

Apply every pending migration in lexical order:

```sh
python scripts/migrate.py
```

The runner is idempotent: it records each applied filename in the `schema_migrations` table and skips files that are already tracked. Re-running it is safe. Optional selectors (`--only`, `--up-to`, `--filter`) are available for targeted runs.

## Running the app

```sh
uvicorn app.main:app --reload
```

Visit `http://127.0.0.1:8000/health`, then open `http://127.0.0.1:8000/operations` and unlock it with your `X_ADMIN_KEY`.

## Tests

With `DATABASE_URL` pointing at a migrated database (the test suite uses it for the integration tests and skips those when it is unset):

```sh
pytest -q
```

## Security and publishing policy

This is a scaffold, not a deployed production API. Do not deploy the draft-read endpoint or the operations studio publicly before adding authentication. Never commit `.env`, X credentials, or database passwords; treat credentials and database URLs as secrets.

Approval must bind to an immutable content version. AI-generated third-party replies stay human-published unless independently authorized by X. Approving a draft never publishes it automatically.
