CREATE INDEX IF NOT EXISTS "idx_artifacts_expires" ON "dw_artifacts" ("status", "expires_at");
