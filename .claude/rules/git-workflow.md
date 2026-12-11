# Git 工作流

开工先检查 `git status --short --branch`、`git branch -vv` 和 `git remote -v`，保留在途修改。贡献分支、push 远端与 MR 目标按当前任务确认；跟踪关系是证据，不能单独据此推断授权或合入目标。

- 中文 Conventional Commits：`type(scope): 中文描述`。feat 按根指南拆代码、测试、文档连续提交；其余类型按任务边界提交。
- 选择性暂存并核对 diff，不提交凭据、运行数据、依赖或构建产物。
- Python 做增量 Ruff、类型和相关测试检查；前端改后 lint/build；schema 同时维护实际支持的两种元库方言。
- 普通产品改动直接提交贡献分支。基座源码位于被忽略的本机目录，验证后生成快照并交归档器输出 patch；不直接提交整套基座。
- 推送或创建 MR 使用本次明确选择的远端、来源和目标，不照抄其他成员的命令。提交授权不自动包含合并、发布等动作。
- 普通分支遵循所选目标的保护策略；归档器仅为受管输出使用 force-with-lease，不把它推广为普通分支推送方式。
- MR 描述写明问题、行为、验证及配套版本；若同时改源码和基座，分别评审并验证最终组合。

详细操作见 [仓库与交付](../../docs/agent-guide/repository-and-delivery.md) 和 [双路径开发](../../docs/agent-guide/patch-only-development.md)。
