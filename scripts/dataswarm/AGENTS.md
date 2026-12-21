# DataSwarm 工程脚本

自研源码、文档、配置及脚本通过普通 MR 合入本次任务明确选择的开源目标。仅基座修改通过 patch 归档 MR。规约：[S15](../../docs/specs/S_15_build-delivery-and-archive.md)，操作：[双路径开发](../../docs/agent-guide/patch-only-development.md)。

## 目录导航

| 模块 | 职责 |
|---|---|
| fork/archive_delta.py、_fork_lib.py | 读取开源最新目标树，只替换 dataswarm/patch/dataswarm.patch |
| fork/verify_equivalence.py | 验证基座子树真实回放及非 patch 文件与目标一致 |
| assemble_build.py | 锁定基座子树 + patch + 当前开源产品文件，导出独立完整 Git 工程 |
| fork/sync_baseline.py | 仅三方合并基座子树，生成独立升级分支，不移动当前工作区 |
| fork/onboard.py、setup_dev.py | 开源贡献者环境、可选内部基座工作仓 |
| fork/dev_workspace.py | 同目录恢复被忽略的基座、检查本地修改、保存供归档的基座快照 |
| build_dataswarm_dist.py、release_dataswarm.py | 干净对象树导出、前端构建产物与产品包 DDL 注入、内置 DuckDB excel 扩展下载注入、wheel 自检。校验 OSSIE、本体、dwcli 及系统插件，不允许业务资产落回基座 |

## 当前约束

1. patch MR 相对开源目标只能改变指定 .patch 文件；包括领先的文档在内的所有其他文件保持 blob 与模式。这是用户决定，来源 F06 与归档端到端测试。
2. 恢复只导入 jiuwenswarm/ 与配套 jiuwenbox/，两者代码及运行资源修改进入基座 patch；组件 docs/、多语言 README、CHANGELOG 和开发指南走普通 MR。基线版本配置普通 MR；不能归档时顺带复制产品源码或配置。
3. 测试/归档按 Git ref；工作区未提交变更不等于锚点内容。dry-run 可在 dirty 工作区运行但明确指定锚点，生成/推送仍要求已提交。
4. patch/git archive 禁用 autocrlf，补丁按 bytes 处理。构建只能覆盖自身标记的目录。
5. 归档、提交、推送和发布按用户授权，不因读取本页自动执行。
6. 开源日常开发在根目录恢复两个被忽略的基座目录；输入变化时有本地修改就拒绝覆盖，显式 --discard 才丢弃基座源码修改。不能自动取消跟踪内部完整仓的基座。来源：S15 开发恢复不变量及 test_dev_workspace.py。
7. 基线按 baseline.json 的 ref 取基座仓 tag；基座仓没有该 tag 时按锁定 commit 浅取并在本地建同名 tag，同名 tag 指向其他提交即拒绝。来源：S15 基线配置不变量及 test_fork_tools.py。

## 验证

归档与恢复：python -m pytest scripts/dataswarm/fork/tests -q。启动技能：tests/unit_tests/test_product_skills.py。构建后检查 wheel 内技能仅在 dataswarm/skills，jiuwenbox 源码、策略和 CLI 随产品 wheel 打包。
