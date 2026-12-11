CREATE TABLE IF NOT EXISTS "dw_semantic_side_effect_tasks" (
  "task_id" TEXT PRIMARY KEY,
  "event_id" TEXT NOT NULL,
  "operation_id" TEXT NOT NULL,
  "source_id" TEXT NOT NULL,
  "target" TEXT NOT NULL,
  "status" TEXT NOT NULL DEFAULT 'pending',
  "attempts" INTEGER NOT NULL DEFAULT 0,
  "last_error" TEXT,
  "next_retry_at" TEXT,
  "created_at" TEXT NOT NULL,
  "updated_at" TEXT NOT NULL,
  "completed_at" TEXT,
  UNIQUE ("event_id", "target")
);
