CREATE TABLE IF NOT EXISTS "dw_knowledge_derivation_jobs" (
  "workspace_id" TEXT NOT NULL,
  "source_id" TEXT NOT NULL,
  "status" TEXT NOT NULL,
  "phase" TEXT NOT NULL DEFAULT '',
  "tables_done" INTEGER NOT NULL DEFAULT 0,
  "tables_total" INTEGER NOT NULL DEFAULT 0,
  "failed_tables_json" TEXT NOT NULL,
  "verdict_failed_json" TEXT NOT NULL,
  "error" TEXT NOT NULL,
  "started_at" TEXT NOT NULL DEFAULT '',
  "finished_at" TEXT NOT NULL DEFAULT '',
  "owner" TEXT NOT NULL DEFAULT '',
  "updated_at" TEXT NOT NULL,
  PRIMARY KEY ("workspace_id", "source_id")
);
