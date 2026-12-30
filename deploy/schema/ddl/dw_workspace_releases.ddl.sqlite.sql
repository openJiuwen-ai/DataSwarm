CREATE TABLE IF NOT EXISTS "dw_workspace_releases" (
  "workspace_id" TEXT NOT NULL,
  "release_id" TEXT NOT NULL,
  "content_digest" TEXT NOT NULL,
  "protocol_version" INTEGER NOT NULL DEFAULT 2,
  "content_bytes" INTEGER NOT NULL DEFAULT 0,
  "asset_counts_json" TEXT NOT NULL,
  "created_by" TEXT NOT NULL DEFAULT '',
  "created_at" TEXT NOT NULL,
  PRIMARY KEY ("workspace_id", "release_id"),
  UNIQUE ("workspace_id", "content_digest")
);
