CREATE TABLE IF NOT EXISTS "dw_workspace_release_binding_refs" (
  "workspace_id" TEXT NOT NULL,
  "release_id" TEXT NOT NULL,
  "ref_id" TEXT NOT NULL,
  "source_name" TEXT NOT NULL,
  "database_name" TEXT NOT NULL DEFAULT '',
  "table_name" TEXT NOT NULL DEFAULT '',
  "column_name" TEXT NOT NULL DEFAULT '',
  "logical_type" TEXT NOT NULL DEFAULT '',
  "resolved_source_id" TEXT NOT NULL DEFAULT '',
  "resolved_table_id" TEXT NOT NULL DEFAULT '',
  "resolved_column_id" TEXT NOT NULL DEFAULT '',
  "resolved_snapshot_id" TEXT NOT NULL DEFAULT '',
  "resolved_generation" INTEGER,
  "created_at" TEXT NOT NULL,
  PRIMARY KEY ("workspace_id", "release_id", "ref_id")
);
