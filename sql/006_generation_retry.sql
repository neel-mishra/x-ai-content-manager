-- Allow one controlled retry for a known malformed OpenCode 400 request.
-- Historical state stays in the same row; attempt_count preserves that a retry occurred.
ALTER TABLE editorial_generations
ADD COLUMN IF NOT EXISTS attempt_count INTEGER NOT NULL DEFAULT 1
CHECK (attempt_count BETWEEN 1 AND 2);
