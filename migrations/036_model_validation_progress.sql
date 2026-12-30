-- Only new progress observations are recorded; old attempts keep their known outcomes.
ALTER TABLE model_build_attempts ADD COLUMN IF NOT EXISTS progress JSON;
