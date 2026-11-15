-- One final controlled retry after improving model response handling.
-- No existing generation records are deleted.
ALTER TABLE editorial_generations
DROP CONSTRAINT IF EXISTS editorial_generations_attempt_count_check;
ALTER TABLE editorial_generations
ADD CONSTRAINT editorial_generations_attempt_count_check
CHECK (attempt_count BETWEEN 1 AND 3);
