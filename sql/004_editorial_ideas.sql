-- Curated ideas are internal editorial candidates, not approved posts.
CREATE TABLE IF NOT EXISTS editorial_ideas (
    id BIGSERIAL PRIMARY KEY,
    source_post_id TEXT NOT NULL REFERENCES source_posts(x_post_id),
    title TEXT NOT NULL,
    core_insight TEXT NOT NULL,
    operator_angle TEXT NOT NULL,
    evidence_status TEXT NOT NULL DEFAULT 'needs_review'
        CHECK (evidence_status IN ('needs_review','verified','rejected')),
    approval_status TEXT NOT NULL DEFAULT 'pending'
        CHECK (approval_status IN ('pending','approved','rejected')),
    privacy_review_required BOOLEAN NOT NULL DEFAULT TRUE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE(source_post_id, title)
);
INSERT INTO editorial_ideas (source_post_id,title,core_insight,operator_angle)
SELECT '2121330026264305719',
       'Evaluation failure or requirements failure?',
       'Evaluation labels can reflect interpretations of policies and business rules rather than objective truth.',
       'Separate failures in model behavior from errors in requirements, labels, and process definitions before changing prompts or models.'
WHERE EXISTS (SELECT 1 FROM source_posts WHERE x_post_id='2121330026264305719')
ON CONFLICT (source_post_id,title) DO NOTHING;
INSERT INTO editorial_ideas (source_post_id,title,core_insight,operator_angle)
SELECT '2121329974502166956',
       'Company memory is an agent infrastructure problem',
       'Shared knowledge capture gives agents access to decisions, context and working conventions.',
       'Treat approved knowledge and decision history as a maintained operational dependency, with ownership and review cycles.'
WHERE EXISTS (SELECT 1 FROM source_posts WHERE x_post_id='2121329974502166956')
ON CONFLICT (source_post_id,title) DO NOTHING;
