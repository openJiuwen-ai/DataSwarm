CREATE TABLE IF NOT EXISTS `dw_workspace_release_state` (
  `workspace_id`       VARCHAR(100) NOT NULL,
  `active_release_id`  VARCHAR(100) NOT NULL,
  `set_at`             VARCHAR(30) NOT NULL,
  `set_by`             VARCHAR(100) NOT NULL DEFAULT '',
  PRIMARY KEY (`workspace_id`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
