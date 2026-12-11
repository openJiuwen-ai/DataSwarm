# 编码规范

Python 用 `ruff check` / `mypy`，前端用 `tsc` / `eslint` 兜底格式与类型；这里只写工具查不出来的约定。

## 通用

- 行宽 120，4 空格缩进；引号风格跟随所在文件，勿混用
- 早返回处理边界情况；捕获具体异常，禁裸 `except` / 空 `catch {}`
- 外部命令用 `shutil.which()` 取绝对路径，禁 `shell=True`
- Import：标准库 → 第三方 → 项目内部（`jiuwenswarm.*`），每组空一行

## Python

- 公共函数须有类型注解和 docstring（Args/Returns/Raises）
- 文件操作用 `with`；不可变契约的 dataclass 用 `@dataclass(frozen=True)`（如 `ChangeContext`）

## 前端（TypeScript + Vite + React）

- 禁用 `any`（用具体类型或泛型）；禁 `@ts-ignore`（用 `@ts-expect-error <原因>` 并尽快消除）
- 纯逻辑模块（parser/state/batcher）用 `node --test` 单测，脚本名 `test:<module>`，参考 `test:governance-session-store` 的编排方式
- 状态管理跟 `stores/` 下既定模式（`chatStore`、`toolResultLifecycle`），勿引入新状态库
- 可视化复用已接入库：图表 ECharts、DAG/血缘 @xyflow/react、代码编辑 CodeMirror；样式 Tailwind 优先

## 测试

- Python：pytest，位置 `tests/unit_tests/`，命名 `test_*.py` 按模块分目录，异步 `--asyncio-mode=auto`，覆盖率目标 ~80%
- 前端：`node --test`，位置 `jiuwenswarm/channels/web/frontend/tests/`，命名 `*.test.mjs`
- 详见 [TESTING.md](../../TESTING.md)
