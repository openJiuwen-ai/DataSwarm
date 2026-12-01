# 构建、交付与分支归档

## 元信息

| 项 | 值 |
|---|---|
| 类型 | spec |
| 关联模块 | `scripts/dataswarm/{fork/archive_delta,fork/verify_equivalence,fork/sync_baseline,assemble_build,release_dataswarm,build_dataswarm_dist}.py`、`scripts/dataswarm/sync_manifest.yaml`、`scripts/dataswarm/fork/{fork_config,onboard,setup_dev}.py` |
| 最近一次修订日期 | 2026-12-01 |
| 关联 feature | （暂无） |

## 范围 / 边界

本规约管：五 remote 分支模型、`develop_oss` 共源开发、`MR` 归档生成物、patch 零排除与还原不变量、归档自校验与防回退、等价门禁、CI 回放构建、显示清单（sync manifest）。

本规约不管：各业务表语义（S05/S08/S10）、技能运行目录（S12）。

## 不变量

1. **五个 remote**：`dev-hub`（共源 `develop_oss`）、`dev-fork`（成员开发 fork）、`mr-hub`（交付合入仓，`develop` = 归档目标，`main` = 定版）、`mr-fork`（交付 fork，`MR` 分支由脚本单点写入）、`baseline`（基线 tag）。fork 地址因人而异，由 `onboard.py` 配置，永不写死。
2. **还原不变量**（强断言，归档内建自校验 + verify 双层）：`基线 tag + git apply patch == develop_oss@anchor 全树`。外部还原只要一条路：`clone 基线 tag + apply patch`。
3. **patch 零排除**：任何"只把代码打补丁、文档另放"的分通道设计都不合口径——patch 必须能独立还原全树。tests 全部在 patch 内。
4. `develop_oss` 是共源真相源；历史根固定为浅基线快照（不携带基线仓祖先）。成员在 `dev-fork` 日常演进，经 GitCode MR 合入 `dev-hub:develop_oss`，合入后各自 `git pull dev-hub develop_oss`。
5. `MR` 是归档生成物，**只允许 `archive_delta.py` 写入**（单 commit 重挂：parent = `mr-hub:develop` tip，MR diff 永远只显本次增量）；force-with-lease 是脚本内置行为，开发分支禁 force。
6. 归档器防线：还原自校验（默认开，`--no-compose-check` 仅调试）；防锚点回退（本次 anchor 必须包含已记录 anchor，旧 anchor 不可达默认中止，`--accept-anchor-reset` 显式豁免）；漂移检测（MR 旧 tip 无 `Archive-from` trailer 且非合入目标 tip → 中止）。
7. **归档前必须基于 upstream 最新**：先 `git fetch dev-hub`，确认 `git rev-list --count develop_oss..dev-hub/develop_oss` 为 0；落后先 pull 再归档，否则 patch 漏掉他人已合入提交。
8. eol 纪律：patch 生成与消费显式 `core.autocrlf=false`；`.gitattributes` 声明 `*.patch -text`；assemble 的基线 checkout 一律 `-c core.autocrlf=false` 物化，patch 从 git 对象层导出（`cat-file`），不信任工作区字节。
9. `.claude/` 只交付 `rules/`（dev 侧）；settings/hooks/skills/commands 等个人资产 git 不追踪。
10. **MR 分支显示层**：含 `AGENTS.md`（根/模块/docs）与 `.claude/rules`；不含 `CLAUDE.md` 与 `.claude/` 其余个人资产。显示层入口由 `AGENTS.md` 承担。
10a. **后续（另行处理）**：另一个开发者将把显示层调整为「只同步代码 + AGENTS.md」，并把归档工具改为在 parent 树（`mr-hub:develop`）上叠加，以保留 jiuwen 仓自有 docs；本条不属当前实现。
11. `scripts/` 白名单只放 DataSwarm 自研（dataswarm/dev/dw-ops/verify/ci）；基座脚本还原后由基线自带；fork 工具链与私配置不外发。
12. CI 流水线挂在 MR 分支：`assemble_build.py --refresh` 浅 clone 基线 tag + apply patch → `build/` → `build/` 内本地提交（`git add -A -f`）→ `release_dataswarm.py` 出 whl → 上传 OBS。归档根不能直接跑 `release_dataswarm.py`（布局 guard 会拒绝）。
13. 基线取脚本常量（jiuwenswarm 公共仓 + `workswarm0.2.6`），可用 `DATASWARM_BASELINE_REPO`/`DATASWARM_BASELINE_TAG` 覆盖；不读 commit message。克隆默认跳过 LFS 媒体。

## 接口契约

- `scripts/dataswarm/fork/archive_delta.py`：`--anchor`（默认 HEAD）、`--baseline`、`--dev-ref`、`--target-remote`（默认 `mr-fork`）、`--target-branch`、`--dry-run`（只构造打印，不建 commit/不推）、`--push`、`--report-json`、`--no-compose-check`、`--accept-anchor-reset`。
- `scripts/dataswarm/fork/verify_equivalence.py`：`--archive-ref`（本地 MR 或 `mr-fork/MR`/`mr-hub/develop`）、`--baseline`；基线 + `git apply --cached` 强断言。
- `scripts/dataswarm/fork/sync_baseline.py <新tag>`：merge-tree 三方合并；patch 面自动收缩，重跑归档。
- `scripts/dataswarm/assemble_build.py`：回放基线 + patch → `build/`。
- `scripts/dataswarm/release_dataswarm.py`：跨平台 whl + sha256 + manifest。
- `scripts/dataswarm/sync_manifest.yaml`：显示清单（`项目路径: 仓库路径`）；`load_sync_manifest` 校验路径不重叠且 `git cat-file -e` 存在。
- `scripts/dataswarm/fork/onboard.py` / `setup_dev.py`：入职配置 remotes/分支/依赖。

## 数据结构 / 状态机

- 分支状态：`develop_oss`（共源）→ `archive_delta.py --anchor` → `MR`（单 commit 重挂）→ MR 合入 `mr-hub:develop` → `develop → main` 人工 MR 定版。
- 归档 commit trailer：`Archive-from` / `Baseline-Repo` / `Baseline-Tag`（供 verify 与外部溯源；回放不读 trailer 取基线）。
- 归档树：`dataswarm/patch/dataswarm.patch` + `dataswarm/skills/<rest>` + sync 清单路径（文件形态展示层）。
- CI 产物：`build/dist/dataswarm-release/`（whl / sha256 / manifest + `build_result.json` 含 `commit`/`baseline`/`version`）。

## 与其它 spec 的关系

- 上游：S11 双方言 DDL 必须随 patch；S12 技能目录随 patch/skills。
- 关联：`docs/AGENTS.md` 定义文档体系；本 spec 约束其交付方式（patch 全量 + 显示清单）。
