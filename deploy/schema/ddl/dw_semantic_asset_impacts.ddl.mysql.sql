CREATE TABLE IF NOT EXISTS `dw_semantic_asset_impacts` (
  `impact_id` VARCHAR(255) PRIMARY KEY,
  `workspace_id` VARCHAR(255) NOT NULL,
  `asset_kind` VARCHAR(255) NOT NULL,
  `asset_id` VARCHAR(255) NOT NULL,
  `event_id` VARCHAR(255) NOT NULL,
  `source_id` VARCHAR(255) NOT NULL,
  `reason` LONGTEXT NOT NULL,
  `created_at` VARCHAR(255) NOT NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
