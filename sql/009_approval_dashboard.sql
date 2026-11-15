-- Approval dashboard: immutable revision snapshots and explicit review attestations.
-- No publishing or scheduling behavior is enabled by this migration.
CREATE TABLE IF NOT EXISTS draft_revisions (
  draft_id UUID NOT NULL REFERENCES drafts(id),
  version INTEGER NOT NULL CHECK (version > 0),
  body TEXT NOT NULL,
  recorded_at TIMESTAMPTZ NOT NULL DEFAULT now(),
  PRIMARY KEY (draft_id, version)
);
INSERT INTO draft_revisions (draft_id,version,body)
SELECT id,version,body FROM drafts
ON CONFLICT (draft_id,version) DO NOTHING;

ALTER TABLE approvals
  ADD COLUMN IF NOT EXISTS evidence_reviewed BOOLEAN NOT NULL DEFAULT FALSE;
ALTER TABLE approvals
  ADD COLUMN IF NOT EXISTS privacy_reviewed BOOLEAN NOT NULL DEFAULT FALSE;
ALTER TABLE approvals
  ADD COLUMN IF NOT EXISTS originality_reviewed BOOLEAN NOT NULL DEFAULT FALSE;
CREATE UNIQUE INDEX IF NOT EXISTS approvals_one_decision_per_version
  ON approvals(draft_id,draft_version);
