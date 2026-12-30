CREATE TABLE IF NOT EXISTS `dw_workspace_release_bindings` (
  `workspace_id` VARCHAR(100) NOT NULL,
  `release_id` VARCHAR(100) NOT NULL,
  `status` VARCHAR(20) NOT NULL DEFAULT 'unbound',
  `reason_code` VARCHAR(100) NOT NULL DEFAULT '',
  `reason_detail` VARCHAR(1000) NOT NULL DEFAULT '',
  `checked_at` VARCHAR(30) NULL,
  `bound_at` VARCHAR(30) NULL,
  `created_at` VARCHAR(30) NOT NULL,
  `updated_at` VARCHAR(30) NOT NULL,
  PRIMARY KEY (`workspace_id`, `release_id`),
  KEY `idx_wsrelbind_status` (`workspace_id`, `status`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
