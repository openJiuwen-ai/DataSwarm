CREATE TABLE IF NOT EXISTS `dw_workspace_releases` (
  `workspace_id` VARCHAR(100) NOT NULL,
  `release_id` VARCHAR(100) NOT NULL,
  `content_digest` VARCHAR(64) NOT NULL,
  `protocol_version` INTEGER NOT NULL DEFAULT 2,
  `content_bytes` INTEGER NOT NULL DEFAULT 0,
  `asset_counts_json` TEXT NOT NULL,
  `created_by` VARCHAR(100) NOT NULL DEFAULT '',
  `created_at` VARCHAR(30) NOT NULL,
  PRIMARY KEY (`workspace_id`, `release_id`),
  UNIQUE KEY `uq_wsrel_ws_digest` (`workspace_id`, `content_digest`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
