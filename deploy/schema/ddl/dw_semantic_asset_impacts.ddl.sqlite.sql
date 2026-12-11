CREATE TABLE IF NOT EXISTS "dw_semantic_asset_impacts" (
  "impact_id" TEXT PRIMARY KEY,
  "workspace_id" TEXT NOT NULL,
  "asset_kind" TEXT NOT NULL,
  "asset_id" TEXT NOT NULL,
  "event_id" TEXT NOT NULL,
  "source_id" TEXT NOT NULL,
  "reason" TEXT NOT NULL,
  "created_at" TEXT NOT NULL
);
