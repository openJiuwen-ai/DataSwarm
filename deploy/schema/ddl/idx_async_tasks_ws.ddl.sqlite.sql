CREATE INDEX IF NOT EXISTS "idx_async_tasks_ws" ON "dw_async_tasks" ("workspace_id", "created_at");
