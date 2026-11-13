-- Initial read-only research cache. No publishing or engagement mutations.
CREATE TABLE IF NOT EXISTS source_posts (
    x_post_id TEXT PRIMARY KEY,
    author_x_id TEXT,
    author_handle TEXT,
    body TEXT NOT NULL,
    created_at TIMESTAMPTZ,
    fetched_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    source_query TEXT NOT NULL,
    post_url TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_source_posts_fetched ON source_posts(fetched_at DESC);
