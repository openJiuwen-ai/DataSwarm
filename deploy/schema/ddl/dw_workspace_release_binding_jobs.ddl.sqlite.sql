CREATE TABLE IF NOT EXISTS "dw_workspace_release_binding_jobs" (
  "job_id" TEXT PRIMARY KEY,
  "workspace_id" TEXT NOT NULL,
  "release_id" TEXT NOT NULL,
  "event_id" TEXT NOT NULL DEFAULT '',
  "status" TEXT NOT NULL DEFAULT 'queued',
  "attempts" INTEGER NOT NULL DEFAULT 0,
  "last_error" TEXT NOT NULL DEFAULT '',
  "next_retry_at" TEXT,
  "created_at" TEXT NOT NULL,
  "updated_at" TEXT NOT NULL
);
