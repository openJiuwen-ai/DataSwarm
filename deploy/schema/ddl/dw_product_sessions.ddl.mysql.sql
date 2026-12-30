CREATE TABLE IF NOT EXISTS `dw_product_sessions` (
  `session_id`          VARCHAR(100) NOT NULL,
  `workspace_id`        VARCHAR(100) NOT NULL,
  `release_id`          VARCHAR(100) NULL,
  `status`              VARCHAR(20) NOT NULL DEFAULT 'open',
  `closed_at`           VARCHAR(30) NULL,
  `client_metadata_json` TEXT NULL,
  `created_at`          VARCHAR(30) NOT NULL,
  `updated_at`          VARCHAR(30) NOT NULL,
  PRIMARY KEY (`session_id`),
  KEY `idx_psess_ws_status` (`workspace_id`, `status`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
