CREATE INDEX IF NOT EXISTS "idx_async_tasks_status" ON "dw_async_tasks" ("status", "created_at");
