CREATE TABLE IF NOT EXISTS `dw_source_tombstones` (
  `source_id` VARCHAR(100) NOT NULL,
  `workspace_id` VARCHAR(100) NOT NULL,
  `physical_key` VARCHAR(73) NOT NULL,
  `binding_generation` BIGINT NOT NULL DEFAULT 1,
  `operation_id` VARCHAR(100) NOT NULL,
  `deleted_at` VARCHAR(30) NOT NULL,
  PRIMARY KEY (`source_id`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
