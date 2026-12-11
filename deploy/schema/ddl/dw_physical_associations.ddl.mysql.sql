CREATE TABLE IF NOT EXISTS `dw_physical_associations` (
  `association_id` VARCHAR(64) NOT NULL,
  `workspace_id` VARCHAR(100) NOT NULL,
  `asset_kind` VARCHAR(32) NOT NULL,
  `asset_id` VARCHAR(200) NOT NULL,
  `source_id` VARCHAR(100) NOT NULL,
  `binding_generation` BIGINT NOT NULL,
  `target_kind` VARCHAR(16) NOT NULL,
  `target_id` VARCHAR(500) NOT NULL,
  `status` VARCHAR(16) NOT NULL DEFAULT 'active',
  `invalid_reason` VARCHAR(500) NOT NULL DEFAULT '',
  `invalid_event_id` VARCHAR(64) NOT NULL DEFAULT '',
  `created_at` VARCHAR(30) NOT NULL,
  `updated_at` VARCHAR(30) NOT NULL,
  PRIMARY KEY (`association_id`),
  KEY `idx_physical_associations_source` (`workspace_id`, `source_id`, `binding_generation`, `status`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
