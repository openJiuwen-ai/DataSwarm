# 构建、交付与 patch 归档

## 元信息

| 项 | 值 |
|---|---|
| 类型 | spec |
| 关联模块 | scripts/dataswarm/fork/、assemble_build.py、build_dataswarm_dist.py、dataswarm/baseline.json |
| 最近一次修订日期 | 2026-12-20 |
| 关联 feature | F_06_product-skills-and-patch-only-mr.md、F_08_baseline-untagged-commit.md、[F_13](../features/F_13_backend-system-extensions.md)、[F_16](../features/F_16_duckdb-bundled-excel-extension.md) |

## 范围 / 边界

本规约定义普通源码 MR 与 patch 归档 MR 的两条路径、基座子树恢复、目标文件保留、基线升级和构建。旧的产品全树归档/展示层由此退役；历史 V5 归档使用对应历史工具回放，不套用 V6 子树规则。

## 产品资源与实例初始化

产品本体及 OSSIE 文件位于 `dataswarm/resources/`。构建时将 `deploy/schema/` 注入 `dataswarm/resources/deploy-schema/`，wheel 校验四个插件所需资产、双方言 DDL 和独立 dwcli。DuckDB excel 扩展按 `pyproject.toml` 精确锁定的 duckdb 版本与支持的平台从官方扩展仓库下载，注入 `dataswarm/resources/duckdb-extensions/v<版本>/<平台>/` 随 wheel 分发；运行时优先加载包内匹配扩展，缺失或失败再回退环境已装扩展与 pandas。基座包不接收产品资源。
产品启动先确定实例，再准备模型默认值、结果保护、技能及首次插件部署。初始化取消、失败或只查询状态时不部署。显式的上下文窗口、温度和开关值优先，宿主动态新增模型仍有原有运行时回退。

插件部署从 `dataswarm/extension/*/` 与 `dataswarm/adapters/jiuwenswarm/*/plugin/` 发现清单。wheel 随包分发适配插件的清单、入口和 `assets/` 下已构建的页面资源。开发重启脚本显式刷新内置插件副本，正式实例沿用首次安装策略。见 [F18](../features/F_18_analysis-panel-adaptation.md) 与 [F19](../features/F_19_branding-appearance-extension.md)。

## 不变量

1. MR 目标、贡献分支及 remote 别名由本次任务和本地配置明确选择，不固定团队分支或个人拓扑。引擎、技能、CLI、文档、配置、测试和脚本全部直接通过普通 MR 合入。开源源码及文档可以领先内部仓，不能用内部快照覆盖。
2. 归档提交的 parent 是归档时最新开源目标 tip，唯一允许的文件差异为 dataswarm/patch/dataswarm.patch。其他文件的路径、blob、模式完整继承目标；不从内部锚点收集任何正常文件。
3. patch 仅表示锁定基线到来源锚点中 jiuwenswarm/ 与配套 jiuwenbox/ 下的直接源码树修改。产品技能已经迁到 dataswarm/skills，不再有“基座内新增技能例外”。
   组件 docs/ 目录、README（含多语言版本）、CHANGELOG、AGENTS.md 和 CONTRIBUTING.md 等开发文档由普通 MR 维护，即使紧邻基座源码也不进 patch；需要交付的组件文档迁入产品 docs/base-components/，普通源码分支不因文档而出现基座目录。基座及配套目录不生成或交付产品 AGENTS.md。上游内置技能及 prompt 的运行材料仍属基座资源，不能仅按 .md 后缀剔除；产品新增技能全部迁出。
4. 恢复取基座的 jiuwenswarm/ 与配套 jiuwenbox/ 子树，二者使用同一基线 commit。jiuwenbox 源码、策略和 CLI 随产品 wheel 打包，不新增外部 Git 安装依赖。根目录构建配置、产品源码、文档等来自当前开源 Git ref，其他目录不因同级位置自动裁剪。
5. 基线配置 dataswarm/baseline.json 记录 format_version=6、repo、ref、精确 commit、source_paths=["jiuwenswarm/", "jiuwenbox/"]，通过普通 MR 维护。基座仓有与 ref 同名的 tag 时，精确 commit 必须是该 tag 解引用后的 commit，不能误用 annotated-tag 对象；基座仓没有该 tag 时按精确 commit 浅取基线并在本地建同名 tag，ref 选用不与本仓分支重名的名称。
6. 归档边界与基座还原分别验证：基座子树恢复结果等于来源子树；归档非 patch 文件等于目标 tip。开源产品文件不与内部来源锚点全树比较。
7. 归档分支由脚本单点写入；防来源锚点回退、外部漂移、force-with-lease 并发保护保留。普通源码分支直接编辑，不套用归档生成物限制。
8. eol：patch 和 git archive 导出显式 core.autocrlf=false，*.patch -text；从 Git 对象读源，不依赖工作区 smudge 后的内容。
9. 构建使用独立输出目录，目标已有无归属标记的目录拒绝覆盖。--refresh 只替换本工具标记的构建目录，保证已删除产品文件不复活。
10. 基座升级仅对旧基线、修改树、新基线的 jiuwenswarm/ 与 jiuwenbox/ 做三方合并，产出独立升级分支，当前工作树不移动。配置修改普通 MR、新 patch 归档 MR，协调版本依赖并测试最终组合。
11. 开源日常开发直接在检出根目录恢复两个基座目录，根 .gitignore 排除它们；产品代码直接使用工作区版本。已有 Git 跟踪的基座不能由开发恢复器覆盖或自动取消跟踪。
12. 开发恢复状态存放于当前 worktree 的 Git 私有目录。恢复输入为工作区 baseline.json 与 patch；输入未变时不覆盖本地文件，输入变化且基座有修改时拒绝更新。显式 --discard 才丢弃基座修改；不修改产品文件。
13. 基座快照只采集源码和运行资源的新增、修改、删除、二进制及可执行模式。未跟踪的缓存、依赖、构建输出和凭据不采集；邻近开发文档提示迁到产品 docs。快照保存为本地独立分支，产品分支与 patch 文件不移动，归档器仍是 patch MR 的唯一写入口。

## 接口契约

- archive_delta.py：--dev-ref/--anchor 指定含基座源码的稳定提交，--dry-run 预演，--push 明确生成并推送归档，--report-json 输出文件边界报告。来源默认 HEAD，忽略式开发显式指定快照 ref；MR 目标由 --hub-remote/--hub-branch、归档推送由 --target-remote 明确指定，或读取本地 dataswarm.delivery.* Git 设置。缺目标拒绝执行，不能猜测工作分支。--dry-run 不移动 refs；有未提交修改时仍只使用指定的 Git 锚点。
- verify_equivalence.py：--archive-ref、--target-ref、--baseline；验证来源基座子树与归档目标文件边界。普通 MR 继续前进时可定位当前 patch 的来源归档验证，不要求产品文件回退。
- assemble_build.py：--ref 默认 HEAD，--output 默认 build，--refresh 从零替换受管输出。只导出锁定基座子树、应用 patch、导出当前开源产品源码；初始化完整组合树的本地 Git HEAD，供现有发布器从对象层构建。
- sync_baseline.py：新 tag、--source-ref、--dry-run；生成升级分支，不自动切换或推送。
- onboard.py：只验证已有 remote、保存显式选择的本地 Git 交付设置，可选调用 setup_dev.py；不创建 remote、切换分支或推送。共享 fork_config 只保留格式默认值，基线以 baseline.json 为准。
- dev_workspace.py restore/status/snapshot：同目录恢复、检查本地差异、生成含基座源码的稳定快照；restore --discard 显式丢弃本地基座修改。snapshot 输出 base-workspace/<产品分支>，可作为 archive_delta.py 的 --dev-ref；快照包含已提交产品版本，不吸收未提交产品文件，基线配置和 patch 必须先提交。后续快照继承前次快照以保持锚点前进。
- setup_dev.py：完整内部工作树直接安装；开源源码检出调用开发恢复器，在检出根目录 uv sync --locked（默认 editable）并准备前端依赖，不切入 build。

## 状态与溯源

归档提交 trailer 含 Archive-from、Archive-target、Archive-Format: 6、Baseline-Repo、Baseline-Tag、Baseline-Commit。恢复以开源分支的 baseline.json 为准；trailer 供审计和独立验证，不夹带额外配置文件。

CI 普通源码 MR 与 patch MR 使用相同恢复入口，再运行测试/前端构建/发布。配套变更通过两个关联 MR 评审，不在 patch 归档中夹带产品接入代码、文档或基线配置。

## 与其他 spec 的关系

S12 管理产品技能与启动同步；技能、S11 schema 和其他产品资产通过普通 MR。具体开发操作见 ../agent-guide/patch-only-development.md。历史全树模型的决策保留在 F01，V6 变更及拒绝方案见 F06。

## 普通源码交付目录

普通源码 MR 的 deploy 只保留 schema，packages 只保留 dwcli；不交付 yuanrong、
observability、docker、TUI 独立包及基座桌面/Harmony/NFS/旧构建/压力验收脚本。
scripts 保留产品 dataswarm、dev、dw-ops、verify 和 CI 入口，退役的一次性 Doris
元库迁移与旧 manifest 诊断脚本不交付。third_party/playwright-mcp 是浏览器运行时
构建输入，需要保留；测试覆盖产品源码与集成，不能因为裁剪脚本引入缺失模块。
交付路径由 scripts/dataswarm/_source_layout.py 的 is_product_delivery_path 守护。

产品新增回归使用独立文件，不在原始基座测试中追加用例后整份迁出。测试迁出按
断言的产品目的和实际功能差异审核，不能只看 Git blob 是否不同；版权头、格式、
编码、测试等待和跳过规则的变化不构成整份交付理由。必要 fixture 单独维护，
仅当原有断言必须随被修改行为改变、且无法用独立产品回归表达时才保留基座测试修改。
