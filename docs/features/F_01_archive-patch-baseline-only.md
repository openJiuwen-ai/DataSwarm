# 归档补丁只含基座改动，其余正常合入

## 元信息

| 项 | 值 |
|---|---|
| 日期 | 2026-12-04 |
| 范围 | `scripts/dataswarm/fork/`、`scripts/dataswarm/assemble_build.py`、`docs/specs/S_15`、`.claude/rules/branch-model.md` |
| 测试基线 | `scripts/dataswarm/fork/tests` 8 项通过（端到端门禁）；真实仓 `archive_delta.py --dry-run` 还原自校验零差异 |
| Refs | — |

## 背景

数据知识引擎拆分完成之后，引擎代码全部在 `dataswarm/knowledge/` 下，对基座（`jiuwenswarm/`）
的修改收敛到少数接入点（会话 rail、命令行、web 进程的转发段）。此前 V4 归档口径是
「patch = 全部内容差异（零排除）」：MR 分支上评审者看到的是一整块包含 3600+ 文件差异的
补丁，DataSwarm 自己的代码、文档、技能全在补丁里，评审不了；补丁面也无法反映「对基座
到底改了多少」。

## 决策

用户 2026-12-04 决定：**补丁只含对 `jiuwenswarm/`（基座）的修改；DataSwarm 自己的代码、
文档、技能以正常方式合入 MR 分支**；允许改打包/归档脚本。落地为 V5 口径：

- patch 范围：`jiuwenswarm/` 下的全部改动（新增技能除外——技能是产品内容，正常合入），
  加上 `jiuwenswarm/` 之外**基座自有文件**的修改与删除（M/D 必然是基座自有，比如
  `pyproject.toml`、`README.md`、基座测试）
- 其余（`dataswarm/` 包、`tests/`、`docs/`、`deploy/`、`scripts/`、技能、`AGENTS.md`、
  `.claude/rules` 等 DataSwarm 新增）以**真实路径**作为 MR 分支的正常文件合入——MR diff
  里是可评审的正常文件
- 还原不变量：`基线 tag + git apply patch + 复制 MR 分支文件（dataswarm/patch/ 除外）
  == develop_oss@anchor 全树`
- 同步清单 `sync_manifest.yaml` 随之退役：所有非基座改动都自动按规则合入，不再需要
  手工维护的白名单映射

## 拒绝的方案

- **保留 V4（patch 全量）**：补丁面不反映基座改动量；评审者面对一整块巨型补丁，违反
  「最重要的是减少 patch」的初衷
- **patch 含基座 M/D 之外再含 `jiuwenswarm/` 之外的新增文件**：新增文件（如 `dataswarm/`
  包）是 DataSwarm 自己的资产，放进补丁只会让补丁变大，评审也看不到正常文件形态
- **保留 sync 清单机制做文件放置**：清单要手工维护且与实际分类规则容易漂移；V5 的
  分类规则（`is_patch_scope`）由代码定义、由测试锁定，零维护
- **把新增技能也放进 patch**：技能是产品内容（SKILL.md/脚本），评审应在 MR 里看到正常
  文件；只有对基座已有技能的修改（M/D）留在补丁里

## 验证

- 端到端门禁 `scripts/dataswarm/fork/tests`（8 项）：分类纯函数、引号转义路径还原、
  补丁段落过滤、真实 sandbox 仓的归档/双通道还原/等价门禁/漂移检测/防回退/幂等
- 真实仓 `archive_delta.py --dry-run`：还原自校验「基线 + patch + MR 文件 vs anchor 全树」
  零差异；分类统计与全量核对一致

## 已知遗留

- 外部 CI 工程脚本（`ci_build.sh`，不入仓）按旧口径写死「clone + apply patch」回放；改由
  `assemble_build.py` 内部吸收双通道（apply patch + 复制归档树其余文件），CI 脚本调用方式
  不变，但需回归一次 CI 流水线确认
- 交付仓 `mr-hub:develop` 上已合入的历史归档 commit 仍是 V4 形态；下一次归档后 MR diff
  会显示文件从 `dataswarm/skills/` 等旧路径消失、真实路径出现——属预期，评审时说明即可
