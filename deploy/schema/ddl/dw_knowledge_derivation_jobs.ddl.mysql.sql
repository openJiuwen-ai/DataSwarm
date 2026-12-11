CREATE TABLE IF NOT EXISTS `dw_knowledge_derivation_jobs` (
  `workspace_id` VARCHAR(128) NOT NULL,
  `source_id` VARCHAR(128) NOT NULL,
  `status` VARCHAR(32) NOT NULL,
  `phase` VARCHAR(32) NOT NULL DEFAULT '',
  `tables_done` INT NOT NULL DEFAULT 0,
  `tables_total` INT NOT NULL DEFAULT 0,
  `failed_tables_json` LONGTEXT NOT NULL,
  `verdict_failed_json` LONGTEXT NOT NULL,
  `error` TEXT NOT NULL,
  `started_at` VARCHAR(30) NOT NULL DEFAULT '',
  `finished_at` VARCHAR(30) NOT NULL DEFAULT '',
  `owner` VARCHAR(64) NOT NULL DEFAULT '',
  `updated_at` VARCHAR(30) NOT NULL,
  PRIMARY KEY (`workspace_id`, `source_id`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
