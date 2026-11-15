-- Permit one final supervised retry after the previous overlength-output failure.
-- Preserve all prior records and never unlock successful drafts.
ALTER TABLE editorial_generations
DROP CONSTRAINT IF EXISTS editorial_generations_attempt_count_check;
ALTER TABLE editorial_generations
ADD CONSTRAINT editorial_generations_attempt_count_check
CHECK (attempt_count BETWEEN 1 AND 4);
