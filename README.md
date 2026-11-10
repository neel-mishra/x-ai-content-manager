# Neel AI Content Manager — Backend MVP

Private-by-default FastAPI + standard PostgreSQL starter for @neelmishh. Works with Neon (free tier) or local Postgres. No Supabase dependency.

## Included
- FastAPI API with `/health` and read-only `/api/drafts` endpoint
- PostgreSQL schema for ideas, drafts, approvals, scheduled posts, source accounts and metrics
- Canonical voice skill in `skills/neel-voice`
- Environment example and Docker Compose for *optional* local PostgreSQL

## Next steps
1. Create a **private** GitHub repository called `neel-ai-content-manager`.
2. Upload these source files to the repository.
3. Create a free database on Neon, copy its connection URL into `.env` (never commit it).
4. Run `sql/001_initial.sql` in the Neon SQL Editor.
5. Install Python 3.11+, `pip install -r requirements.txt`, then `uvicorn app.main:app --reload`.
6. Visit `http://127.0.0.1:8000/health`.
7. Add OAuth 2.0 PKCE and encrypted credential storage before publishing anything.

**Security:** This is a scaffold, not a deployed production API. No authenticated write endpoints and no automated publishing are enabled. Do not deploy the draft-read endpoint publicly before adding authentication. Never commit `.env`, X credentials, or database passwords.

**Publishing policy:** Approval must bind to an immutable content version; AI-generated third-party replies stay human-published unless independently authorized by X.

Deployment initialized for Vercel.
