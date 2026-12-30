CREATE TABLE IF NOT EXISTS "dw_workspace_release_bindings" (
  "workspace_id" TEXT NOT NULL,
  "release_id" TEXT NOT NULL,
  "status" TEXT NOT NULL DEFAULT 'unbound',
  "reason_code" TEXT NOT NULL DEFAULT '',
  "reason_detail" TEXT NOT NULL DEFAULT '',
  "checked_at" TEXT,
  "bound_at" TEXT,
  "created_at" TEXT NOT NULL,
  "updated_at" TEXT NOT NULL,
  PRIMARY KEY ("workspace_id", "release_id"),
  CHECK ("status" IN ('ready', 'unbound'))
);
