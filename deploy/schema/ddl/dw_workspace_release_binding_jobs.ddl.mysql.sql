CREATE TABLE IF NOT EXISTS `dw_workspace_release_binding_jobs` (
  `job_id` VARCHAR(100) NOT NULL,
  `workspace_id` VARCHAR(100) NOT NULL,
  `release_id` VARCHAR(100) NOT NULL,
  `event_id` VARCHAR(255) NOT NULL DEFAULT '',
  `status` VARCHAR(20) NOT NULL DEFAULT 'queued',
  `attempts` INTEGER NOT NULL DEFAULT 0,
  `last_error` VARCHAR(1000) NOT NULL DEFAULT '',
  `next_retry_at` VARCHAR(30) NULL,
  `created_at` VARCHAR(30) NOT NULL,
  `updated_at` VARCHAR(30) NOT NULL,
  PRIMARY KEY (`job_id`),
  KEY `idx_wsrelbindjob_due` (`workspace_id`, `status`, `next_retry_at`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
