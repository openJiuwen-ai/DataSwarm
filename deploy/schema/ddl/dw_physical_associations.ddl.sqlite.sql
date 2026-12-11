CREATE TABLE IF NOT EXISTS "dw_physical_associations" (
  "association_id" TEXT PRIMARY KEY,
  "workspace_id" TEXT NOT NULL,
  "asset_kind" TEXT NOT NULL,
  "asset_id" TEXT NOT NULL,
  "source_id" TEXT NOT NULL,
  "binding_generation" INTEGER NOT NULL,
  "target_kind" TEXT NOT NULL,
  "target_id" TEXT NOT NULL,
  "status" TEXT NOT NULL DEFAULT 'active',
  "invalid_reason" TEXT NOT NULL DEFAULT '',
  "invalid_event_id" TEXT NOT NULL DEFAULT '',
  "created_at" TEXT NOT NULL,
  "updated_at" TEXT NOT NULL,
  UNIQUE ("workspace_id", "asset_kind", "asset_id", "source_id", "binding_generation", "target_kind", "target_id")
);
