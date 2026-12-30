CREATE TABLE IF NOT EXISTS `dw_workspace_release_binding_refs` (
  `workspace_id` VARCHAR(100) NOT NULL,
  `release_id` VARCHAR(100) NOT NULL,
  `ref_id` VARCHAR(100) NOT NULL,
  `source_name` VARCHAR(100) NOT NULL,
  `database_name` VARCHAR(255) NOT NULL DEFAULT '',
  `table_name` VARCHAR(255) NOT NULL DEFAULT '',
  `column_name` VARCHAR(255) NOT NULL DEFAULT '',
  `logical_type` VARCHAR(100) NOT NULL DEFAULT '',
  `resolved_source_id` VARCHAR(100) NOT NULL DEFAULT '',
  `resolved_table_id` VARCHAR(255) NOT NULL DEFAULT '',
  `resolved_column_id` VARCHAR(255) NOT NULL DEFAULT '',
  `resolved_snapshot_id` VARCHAR(255) NOT NULL DEFAULT '',
  `resolved_generation` INTEGER NULL,
  `created_at` VARCHAR(30) NOT NULL,
  PRIMARY KEY (`workspace_id`, `release_id`, `ref_id`),
  KEY `idx_wsrelref_object` (`workspace_id`, `source_name`, `table_name`, `column_name`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
