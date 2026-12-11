-- Additive schema for Wave 2B: X API idempotency, discovery cursors, and usage logging.
-- scheduled_posts already defines idempotency_key (UUID UNIQUE) and x_post_id (TEXT UNIQUE) in 001.

ALTER TABLE scheduled_posts
  ADD COLUMN IF NOT EXISTS publish_idempotency_key TEXT UNIQUE,
  ADD COLUMN IF NOT EXISTS publish_started_at TIMESTAMPTZ,
  ADD COLUMN IF NOT EXISTS published_at TIMESTAMPTZ;

ALTER TABLE drafts
  ADD COLUMN IF NOT EXISTS publish_idempotency_key TEXT UNIQUE,
  ADD COLUMN IF NOT EXISTS x_post_id TEXT UNIQUE,
  ADD COLUMN IF NOT EXISTS publish_in_flight BOOLEAN NOT NULL DEFAULT FALSE,
  ADD COLUMN IF NOT EXISTS publish_started_at TIMESTAMPTZ,
  ADD COLUMN IF NOT EXISTS published_at TIMESTAMPTZ;

CREATE TABLE IF NOT EXISTS discovery_cursors (
  source_key TEXT PRIMARY KEY,
  since_id TEXT,
  updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS x_api_usage_log (
  id BIGSERIAL PRIMARY KEY,
  endpoint TEXT NOT NULL,
  status INTEGER,
  cost_usd NUMERIC(10, 6) NOT NULL DEFAULT 0,
  meta JSONB NOT NULL DEFAULT '{}'::jsonb,
  created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_x_api_usage_log_created_at
  ON x_api_usage_log(created_at DESC);
