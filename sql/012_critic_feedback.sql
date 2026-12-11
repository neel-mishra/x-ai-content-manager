-- Additive schema for Wave 2A/2C critic feedback and human decision tracking.
CREATE TABLE IF NOT EXISTS critic_feedback (
    draft_id UUID NOT NULL REFERENCES drafts(id),
    draft_version INTEGER NOT NULL CHECK (draft_version > 0),
    critic_score NUMERIC,
    critic_passed BOOLEAN,
    human_decision TEXT CHECK (human_decision IN ('approved', 'edited', 'rejected')),
    decided_at TIMESTAMPTZ,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (draft_id, draft_version)
);
