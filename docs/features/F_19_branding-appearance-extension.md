# DataSwarm 品牌改为 WebUI 外观包，移除基座 branding 注入层

| 项 | 值 |
|---|---|
| 日期 | 2026-12-24 |
| 范围 | `dataswarm/extension/branding/`、`dataswarm/patch/dataswarm.patch` |
| 关联规约 | S15 |
| 前序 | [F04](F_04_reduce-base-runtime-patch.md)、[F15](F_15_iframe-pages-extension.md)（系统插件交付方式） |

## 背景

DataSwarm 品牌此前通过基座 patch 注入：patch 新增 `channels/web/frontend/src/config/branding/` 注入层，并修改 `WelcomeBrand.tsx`、`appearanceBrand.tsx`、`teamMemberAvatar.ts`、`main.tsx`、`vite.config.ts`、`tsconfig.json` 与两个 i18n locale。新基线已提供标准 WebUI 外观部件（`identity`、`welcome`、`mascot`、`replyAvatar`、`teamMemberAvatars` 等），继续在基座里维护一套并行品牌配置重复且增加基线跟进成本。

## 决策

- 新增 `dataswarm.branding` 的标准 extension V2 包，位于 `dataswarm/extension/branding/`，`package.domain` 为 `webui`，只含 `manifest.json` 与 `assets/`（无后端 `extensions`，无前端入口）。manifest 通过 `appearance` 声明：
  - `identity.name`: `DataSwarm`；
  - `welcome.modes.work`：中英文欢迎语后缀；
  - `mascot.src`: `assets/welcome.svg`；
  - `teamMemberAvatars`（`role: leader`）与 `replyAvatar.default`：`assets/assistant-avatar.png`。
- 由 `dataswarm/extension_runtime.ensure_product_extensions` 随其他产品插件首次部署到实例 `extension_pkgs/`；宿主 `extension V2` 的 WebUI 包扫描/发布流程识别 `domain: webui`，不需要修改基座前端代码。
- 从基座 patch 整体移除 branding 注入层：删除 `config/branding/**`、仅品牌使用的 `assets/governance-assistant-avatar.png`；回退 `index.html`、`WelcomeBrand.tsx`、`appearanceBrand.tsx`、`teamMemberAvatar.ts`、`main.tsx`、`tsconfig.json` 到基线；`vite.config.ts` 仅去掉 `@branding-custom` alias/解析；i18n 中 `chat.welcomeHeading` 回落上游默认。基座 patch 中不再包含 branding 注入层及任何 branding 文件/引用。
- 外观部件无法表达的品牌点全部采用上游默认，不再保留基座补丁：欢迎气泡文案与 logo alt、欢迎图自由定位样式（`welcomeImageStyle`）、首屏静态 `<title>`。需要新品牌点时优先新增外观部件或走上游能力，不恢复构建期注入层。

## 拒绝的方案

- 保留 `config/branding` 注入层同时新增外观包：两套品牌来源并存，patch 体积不降。
- 只搬可迁移项、继续用基座 patch 保留气泡文案和欢迎图定位：仍要维护 `WelcomeBrand.tsx` 等基座改造，价值低。
- 为欢迎图定位或任意 i18n 覆盖扩展外观协议：超出通用品牌能力，后续按需提给上游。

## 验证

- `tests/unit_tests/dataagent/test_branding_appearance_extension.py`：`read_webui_package`/`prepare_webui_package` 校验 manifest 与资源，`ensure_product_extensions` 真实部署到 `extension_pkgs/dataswarm.branding/1.0.0`。
- `tests/unit_tests/dataagent/test_analysis_worker_extension.py`：内置插件部署集合包含 `dataswarm.branding`，agentserver Registry 不加载/卸载 webui domain 包。
- `dataswarm/patch/dataswarm.patch` 重新生成并回放校验通过；基座前端源码不再引用 `config/branding` 或 `@branding-custom`。
- `scripts/dataswarm/build_dataswarm_dist.py` 的 wheel 自检文件补充品牌包 manifest 与两个资源。

## 已知遗留

- 原 `welcomeImageStyle` 定位移除后，欢迎图按宿主 `.chat-welcome__banner--mascot` 固定区域渲染；需在实际页面确认视觉效果。
- 首屏加载期间（外观发布前）`<title>` 与 loading 名称沿用上游 `WorkSwarm`，外观生效后为 `DataSwarm`。
- 已运行实例首次升级需要保证旧标记逻辑会补装 `dataswarm.branding`；无需删除其他插件目录。
