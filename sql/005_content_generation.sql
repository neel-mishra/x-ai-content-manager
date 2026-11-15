-- One-shot content generation: two editorial candidates, each at most once.
-- Attempts are recorded before provider calls to prevent accidental duplicate charges.
CREATE TABLE IF NOT EXISTS editorial_generations (
    editorial_idea_id BIGINT PRIMARY KEY REFERENCES editorial_ideas(id),
    draft_id UUID UNIQUE REFERENCES drafts(id),
    state TEXT NOT NULL DEFAULT 'started'
        CHECK (state IN ('started','completed','failed')),
    failure_category TEXT,
    rationale TEXT,
    factual_checks JSONB NOT NULL DEFAULT '[]'::jsonb,
    privacy_flags JSONB NOT NULL DEFAULT '[]'::jsonb,
    model TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    finished_at TIMESTAMPTZ
);
