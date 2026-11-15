-- Store one AI voice review per immutable draft version.
CREATE TABLE IF NOT EXISTS voice_critiques (
    draft_id UUID NOT NULL REFERENCES drafts(id),
    draft_version INTEGER NOT NULL CHECK (draft_version > 0),
    state TEXT NOT NULL CHECK (state IN ('started','completed','failed')),
    model TEXT NOT NULL,
    style_revision TEXT NOT NULL,
    evaluation JSONB,
    failure_reason TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    finished_at TIMESTAMPTZ,
    PRIMARY KEY (draft_id,draft_version)
);
