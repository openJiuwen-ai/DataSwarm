CREATE TABLE IF NOT EXISTS `dw_artifacts` (
  `artifact_id`   VARCHAR(100) NOT NULL,
  `workspace_id`  VARCHAR(100) NOT NULL,
  `task_id`       VARCHAR(100) NOT NULL DEFAULT '',
  `kind`          VARCHAR(50) NOT NULL DEFAULT 'release_export',
  `content_type`  VARCHAR(100) NOT NULL DEFAULT 'application/zip',
  `size_bytes`    INTEGER NOT NULL DEFAULT 0,
  `sha256`        VARCHAR(64) NOT NULL DEFAULT '',
  `object_key`    VARCHAR(200) NOT NULL DEFAULT '',
  `status`        VARCHAR(20) NOT NULL DEFAULT 'ready',
  `expires_at`    VARCHAR(30) NOT NULL,
  `created_by`    VARCHAR(100) NOT NULL DEFAULT '',
  `created_at`    VARCHAR(30) NOT NULL,
  `expired_at`    VARCHAR(30) NULL,
  PRIMARY KEY (`artifact_id`),
  KEY `idx_artifacts_ws` (`workspace_id`, `status`),
  KEY `idx_artifacts_expires` (`status`, `expires_at`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
