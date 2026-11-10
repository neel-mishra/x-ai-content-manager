-- OAuth credentials are encrypted in the application before storage.
CREATE TABLE IF NOT EXISTS x_oauth_pending (
  state_digest TEXT PRIMARY KEY,
  encrypted_verifier TEXT NOT NULL,
  expires_at TIMESTAMPTZ NOT NULL,
  created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS x_oauth_credentials (
  x_user_id TEXT PRIMARY KEY,
  username TEXT NOT NULL,
  access_token_encrypted TEXT NOT NULL,
  refresh_token_encrypted TEXT NOT NULL,
  access_expires_at TIMESTAMPTZ,
  scopes TEXT,
  updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
