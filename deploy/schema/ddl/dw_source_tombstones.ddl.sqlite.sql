CREATE TABLE IF NOT EXISTS "dw_source_tombstones" (
  "source_id" TEXT PRIMARY KEY,
  "workspace_id" TEXT NOT NULL,
  "physical_key" TEXT NOT NULL,
  "binding_generation" INTEGER NOT NULL DEFAULT 1,
  "operation_id" TEXT NOT NULL,
  "deleted_at" TEXT NOT NULL
);
