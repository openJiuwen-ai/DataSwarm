CREATE TABLE IF NOT EXISTS "dw_product_sessions" (
  "session_id" VARCHAR(100) NOT NULL,
  "workspace_id" VARCHAR(100) NOT NULL,
  "release_id" VARCHAR(100),
  "status" VARCHAR(20) NOT NULL DEFAULT 'open',
  "closed_at" VARCHAR(30),
  "client_metadata_json" TEXT,
  "created_at" VARCHAR(30) NOT NULL,
  "updated_at" VARCHAR(30) NOT NULL,
  PRIMARY KEY ("session_id")
);
