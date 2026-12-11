CREATE TABLE IF NOT EXISTS `dw_semantic_side_effect_tasks` (
  `task_id` VARCHAR(150) NOT NULL,
  `event_id` VARCHAR(150) NOT NULL,
  `operation_id` VARCHAR(100) NOT NULL,
  `source_id` VARCHAR(100) NOT NULL,
  `target` VARCHAR(100) NOT NULL,
  `status` VARCHAR(30) NOT NULL DEFAULT 'pending',
  `attempts` INT NOT NULL DEFAULT 0,
  `last_error` TEXT NULL,
  `next_retry_at` VARCHAR(30) NULL,
  `created_at` VARCHAR(30) NOT NULL,
  `updated_at` VARCHAR(30) NOT NULL,
  `completed_at` VARCHAR(30) NULL,
  PRIMARY KEY (`task_id`),
  UNIQUE KEY `uq_sem_side_effect_target` (`event_id`, `target`),
  KEY `idx_sem_side_effect_retry` (`status`, `next_retry_at`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
