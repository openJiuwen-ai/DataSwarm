CREATE TABLE IF NOT EXISTS "dw_datasources" (
  "source_id" TEXT PRIMARY KEY,
  "workspace_id" TEXT NOT NULL DEFAULT '',
  "physical_key" TEXT NOT NULL DEFAULT '',
  "binding_generation" INTEGER NOT NULL DEFAULT 1,
  "current_snapshot_id" TEXT NOT NULL DEFAULT '',
  "source_type" TEXT NOT NULL,
  "name" TEXT,
  "description" TEXT,
  "config" TEXT NOT NULL,
  "db_ref" TEXT NOT NULL,
  "engine" TEXT NOT NULL DEFAULT 'sqlalchemy',
  "enabled" INTEGER NOT NULL DEFAULT 1,
  "config_version" INTEGER NOT NULL DEFAULT 1,
  "created_at" TEXT NOT NULL,
  "updated_at" TEXT NOT NULL,
  UNIQUE ("workspace_id", "physical_key")
);
