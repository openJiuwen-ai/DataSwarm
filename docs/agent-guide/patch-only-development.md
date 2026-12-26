# 自研源码与基座 patch 的开发方式

MR 目标和贡献分支按本次任务与本地仓库配置选择，没有统一强制分支或 remote 别名。开源仓的代码和文档独立演进，尤其文档可能领先内部工作树；以开源目标为准逐项修改，禁止整树覆盖。

## 本地交付配置

普通开发与 setup_dev.py 无需配置归档远端。需要提交 patch MR 时，先查看
`git remote -v`，明确合入仓、贡献 fork 及 MR 目标；不要把当前工作分支或它的
跟踪分支自动当作目标。以下尖括号是占位符，执行前用本次选择替换：

```sh
python scripts/dataswarm/fork/onboard.py --skip-setup --hub-remote <合入仓remote> --hub-branch <MR目标分支> --fork-remote <推送remote>
git config --local --get-regexp '^dataswarm[.]delivery[.]'
```

onboard.py 仅校验已有 remote 并保存显式指定的本地 Git 设置，不新增/覆盖 remote，
不切分支或建立跟踪关系。同仓 linked worktree 共用这些设置，归档前核对。
旧版添加远端的参数不再使用；已有 remote 和配置不会自动迁移或重写。
一次性归档可用 `--hub-remote`、`--hub-branch`、`--target-remote` 和
`--target-branch` 覆盖本地配置。目标未指定时拒绝归档，不默认任何成员的分支。
默认归档输出名 MR 是工具生成物名称，可配置，不是团队工作分支要求。

## 普通 MR

自研引擎、`dataswarm/boot.py`、`dataswarm/skills/`、独立 CLI、文档、配置、测试及工程脚本直接在开源仓贡献分支维护，经普通 MR 合入。基线锁定文件 `dataswarm/baseline.json` 也走普通 MR。普通 MR 不由归档器生成。

## 同目录开发

在开源仓贡献分支执行（需 Python 3.12+、Git、uv，前端另需 npm）：

```powershell
python scripts/dataswarm/fork/setup_dev.py
```

此命令恢复根目录 `jiuwenswarm/`、`jiuwenbox/`，再在当前检出目录执行
`uv sync --locked`（默认 editable）和前端 `npm ci`。两个基座目录由根 `.gitignore`
排除，不需要新增 `build/` 来开发。产品源码仍在 `dataswarm/` 等原路径，未提交修改
也直接参与运行；Python 修改后重启对应服务，前端使用恢复目录里的开发服务。
启动用 `uv run dataswarm-start`，前端进入 `jiuwenswarm/channels/web/frontend` 执行 `npm run dev`。

只恢复或检查基座：

```powershell
python scripts/dataswarm/fork/dev_workspace.py restore
python scripts/dataswarm/fork/dev_workspace.py status
```

恢复读取当前工作区的锁定配置和 patch，不覆盖产品文件。输入不变时保留基座本地
修改；拉取代码后输入变化且基座存在修改时拒绝覆盖。先保存快照或外部备份、协调
新旧版本，再更新。只有明确需要丢弃时执行 `restore --discard`，它只还原基座源码，
保留生成依赖和邻近文档。没有恢复记录的现存目录拒绝接管。状态存放在当前 worktree
的 Git 私有目录，切换分支后也应先检查再恢复。

内部完整仓的基座仍被 Git 跟踪时，不自动取消跟踪或覆盖；`setup_dev.py` 保留原地
安装兼容。上面的忽略式开发只适用于不跟踪基座目录的开源源码分支。

## 同步上游更新

贡献分支落后上游目标分支时，先合并上游，再展开当前基座并解决冲突。

合并前先检查本地基座，有未进入 patch 的修改先保存：

```powershell
python scripts/dataswarm/fork/dev_workspace.py status
```

`changes` 非空表示基座目录有未归档修改。先 `snapshot` 保存到 `base-workspace/<产品分支>`
（合并导致基线或 patch 变化后，snapshot 会拒绝用过期基座生成补丁），或把
`jiuwenswarm/`、`jiuwenbox/` 复制到仓库外备份。

然后合并上游，按所选策略 merge 或 rebase，以 merge 为例：

```powershell
git fetch <上游remote>
git merge <上游remote>/<目标分支>
```

普通源码冲突按开源目标逐项解决，保留本分支仍有效的产品改动，禁止整份覆盖。
`dataswarm/baseline.json` 与 `dataswarm/patch/dataswarm.patch` 可能随上游前进。

patch 文件冲突时禁止用 `--ours` / `--theirs` 选边，也不手工拼接 patch 文本——两边
各有一批基座改动，选边会丢掉另一边的修改。先在共同基线上分别展开两边 patch 得到
两棵基座树，对基座子树做三方合并（`git merge-tree` 或逐文件合并），核对两边改动的
文件都在且冲突已解决、测试通过，再以合并后的基座树继续 `snapshot`、归档。归档器
从完整基座树按基线重新生成 patch（完整 diff），不在旧 patch 文本上叠加。

合并后再次检查基座输入：

```powershell
python scripts/dataswarm/fork/dev_workspace.py status
```

- `inputs_changed` 为 false：基线/patch 未变，沿用现有基座目录。
- `inputs_changed` 为 true 且 `changes` 为空：本地基座无未保存修改，直接展开新输入：

  ```powershell
  python scripts/dataswarm/fork/dev_workspace.py restore
  ```

- `inputs_changed` 为 true 且 `changes` 非空：restore 会拒绝覆盖。先备份本地基座修改，
  再 `restore --discard` 展开新输入，把备份中的修改迁回基座目录并解决冲突、测试。
- `restore` 报 patch 无法应用于基线：说明 patch 与合并后的基线不匹配，对照旧基线把
  本地基座修改重新落到新基线，测试后重新 snapshot 和归档。

基座目录有本地改动（包括迁移回来的修改）时，按 [patch 归档 MR](#patch-归档-mr) 重新
`snapshot`、`archive_delta.py --dry-run`，确认有差异再推送归档。归档分支以开源仓目标
最新 tip 为 parent，普通 MR 前进后重新归档会继承它们的最新内容。

## patch 归档 MR

直接修改本机 `jiuwenswarm/` 和 `jiuwenbox/` 后先测试，再保存基座快照：

```powershell
python scripts/dataswarm/fork/dev_workspace.py snapshot
```

默认生成本地 `base-workspace/<当前产品分支>`，不会切分支、修改主 index、写入
patch 或推送。后续快照继承前次快照，采集基座的新增、修改、删除和二进制；缓存、
依赖、构建输出及本地凭据不采集。邻近开发文档提示先迁到产品 docs；测试放产品
tests，通过普通 MR 提交。快照只带已提交产品版本，基线和 patch 必须先提交。
Windows 保留原文件可执行模式，新文件默认 100644；新增可执行文件需在支持
POSIX 模式的平台设定并核验。产品工作区其他未提交修改不会被吸收或丢弃。

以输出的快照分支作为稳定来源，替换下面的 `<产品分支>`：

```powershell
python scripts/dataswarm/fork/archive_delta.py --dev-ref base-workspace/<产品分支> --dry-run
python scripts/dataswarm/fork/archive_delta.py --dev-ref base-workspace/<产品分支> --push
python scripts/dataswarm/fork/verify_equivalence.py --archive-ref <归档ref>
```

第二条会更新归档分支并推送，只在明确授权交付时执行。归档前提交产品修改，保持
工作区干净。首次从内部锚点切到开源快照历史、旧锚点不可达时，归档器会阻止；确认
当前 patch 已完整继承后，首次归档可显式加 `--accept-anchor-reset`，后续无需重复。
内部完整源码仓仍可用其稳定提交作为 `--dev-ref/--anchor`。

归档分支以开源仓目标最新 tip 为 parent，仅替换 `dataswarm/patch/dataswarm.patch`，其他文件的 blob 与模式完整继承目标。不得收集内部工作树的产品源码或文档。若普通 MR 已前进，重新归档会继承它们的最新内容。

归档提交记录来源锚点、基线精确 commit 和开源目标 tip。门禁验证基座子树还原与非 patch 文件不变，不再要求开源产品文件等于内部锚点。

## CI、构建与复现

```powershell
python scripts/dataswarm/assemble_build.py --output build
cd build
python scripts/dataswarm/release_dataswarm.py
```

组装导出同一锁定基座版本的 `jiuwenswarm/` 和配套 `jiuwenbox/`，应用开源仓的 patch，然后加入当前开源 Git ref 的产品文件。输出为独立完整 Git 工程，可直接执行已有测试与发布脚本；不会覆盖检出目录。再次组装使用 `--refresh`；工具只清理自己创建并标记的输出目录，防止已删除文件复活。
`build/` 不作为日常开发目录，内容不自动同步回产品源码或 patch，刷新前自行保存其中改动。

只有开源仓完成普通源码 MR 和 patch MR 的配套合入后，才具备最终功能。涉及两边的需求关联两个 MR，声明合入顺序并验证组合版本。基线升级也将配置与新 patch 分开评审并协调版本，不通过归档 MR 夹带配置。

## Skill

技能唯一开发目录是 `dataswarm/skills/`。产品启动时先解析实例，初始化成功后及创建 Agent 前由 `dataswarm.boot` 调用 `dataswarm.skill_runtime` 自动部署；知识引擎的 Python 入口调用相同实现。无需手工复制，重启生效；没有新增文件热监听。

运行目录仍为 `$JIUWENSWARM_DATA_DIR/agent/workspace/skills/`。受管文件按 hash 更新、删除；用户静态修改先备份，用户技能、可见性、禁用状态和演进数据保留。`_dw_common` 只作共享库。`catalog.json` 中的 hidden 项不默认安装。
