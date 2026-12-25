#!/bin/bash
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
# 运行态四件套对齐检查：引擎进程 / 前端 dist 产物 / 运行目录技能副本 / 数据目录插件包。
#
# 背景：正式运行的 DataSwarm = 引擎进程 + 同源托管的 SPA dist + 部署到数据目录的技能副本
# + 部署到数据目录的 extension 插件包。任何一件落后（代码已提交但进程/dist/副本没刷新）
# 都会出现「测试全绿、线上行为是旧的」。
# 典型案例：基座 dataEngineUrl 前缀缺 /v1（调用方组错地址）、dist 停在旧构建、
# 插件包停在旧版本（ensure_product_extensions 按 marker 只种一次，升级版永不落地）——
# 这类缺陷引擎侧探针测不到，必须对齐后逐件核验。
#
# 用法：./scripts/dev/verify-running-app.sh [engine_base_url]   # 默认 http://127.0.0.1:30003
set -u

BASE="${1:-http://127.0.0.1:30003}"
ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
FAILED=0

ok()   { echo "[PASS] $1"; }
bad()  { echo "[FAIL] $1"; FAILED=1; }
note() { echo "[NOTE] $1"; }

# ① 引擎进程：健康 + 旧地址下线 + /v1 信封
if curl -sf "$BASE/healthz" >/dev/null 2>&1; then
    ok "引擎 healthz"
else
    bad "引擎不可达（$BASE/healthz）——先 ./scripts/dev/start-knowledge-engine.sh start"
    exit 1
fi
code=$(curl -s -o /dev/null -w '%{http_code}' "$BASE/api/dataagent/workspaces")
[ "$code" = "404" ] && ok "旧地址已下线（404）" || bad "旧地址 /api/dataagent/workspaces 返回 $code（应为 404）"
body=$(curl -sf "$BASE/v1/workspaces" 2>/dev/null | head -c 200)
echo "$body" | grep -q '"request_id"' && echo "$body" | grep -q '"data"' \
    && ok "/v1 成功信封" || bad "/v1/workspaces 应答不是成功信封"

# ② 前端 dist：存在、含 /v1 调用、不早于 src 最新改动
DIST="$ROOT/dataswarm/frontend/dist"
if [ -f "$DIST/index.html" ]; then
    ok "dist 存在"
    if cat "$DIST"/assets/*.js 2>/dev/null | grep -q '/v1/workspaces'; then
        ok "dist 内含 /v1 调用（新请求层已进产物）"
    else
        bad "dist 内没有 /v1/workspaces——产物是旧请求层，重新 npm run build"
    fi
    newest_src=$(find "$ROOT/dataswarm/frontend/src" -type f -newer "$DIST/index.html" 2>/dev/null | head -3)
    if [ -z "$newest_src" ]; then
        ok "dist 不早于 src 最新改动"
    else
        bad "dist 比 src 旧（改动未进产物），重新 npm run build：$newest_src"
    fi
else
    bad "dist 缺失（$DIST）——页面 /embed 将 503，先 npm run build"
fi

# ③ 运行目录技能副本：与开发源一致（skill_runtime 幂等同步后逐文件核对）
SYNC=$("$ROOT/.venv/bin/python" -m dataswarm.skill_runtime 2>/dev/null | tail -1)
echo "$SYNC" | grep -q '"updated": 0' && ok "运行目录技能副本已同步（无需更新）" \
    || { [ -n "$SYNC" ] && bad "技能副本有更新落地（$SYNC）——进程重启后才生效" \
                          || note "skill_runtime 不可执行，跳过副本核对"; }
for f in _dw_common/scripts/dw_client.py dw-metrics/scripts/metric_query.py; do
    if ! cmp -s "$ROOT/dataswarm/skills/$f" "$HOME/.dataswarm/profile/agent/workspace/skills/$f" 2>/dev/null; then
        bad "技能副本与开发源不一致：$f"
    fi
done

# ④ 数据目录插件包：每个产品插件与仓库版本一致（marker 只种一次，版本升级不会自动落地）
EXT_STORE="${JIUWENSWARM_DATA_DIR:-$HOME/.dataswarm}/extension_pkgs"
for m in "$ROOT"/dataswarm/extension/*/manifest.json; do
    pkg_id=$(grep -m1 -o '"id": "[^"]*"' "$m" | cut -d'"' -f4)
    pkg_ver=$(grep -m1 -o '"version": "[^"]*"' "$m" | cut -d'"' -f4)
    if ! [ -f "$EXT_STORE/$pkg_id/$pkg_ver/manifest.json" ]; then
        bad "插件 $pkg_id 运行时缺 $pkg_ver（现存：$(ls "$EXT_STORE/$pkg_id" 2>/dev/null | tr '\n' ' ')）——删 $EXT_STORE/$pkg_id 与 ~/.dataswarm/.$(echo "$pkg_id" | tr '.' '-')-installed 后重启重种"
    elif diff -rq --exclude='__pycache__' "$EXT_STORE/$pkg_id/$pkg_ver" "$(dirname "$m")" >/dev/null 2>&1; then
        ok "插件 $pkg_id $pkg_ver 与仓库一致"
    else
        bad "插件 $pkg_id $pkg_ver 运行时内容与仓库不一致（改码未升版或重种未完成）"
    fi
done

echo ""
[ $FAILED -eq 0 ] && echo "运行态四件套对齐：全部通过" || { echo "运行态四件套对齐：存在落后项，按上面 FAIL 逐条处理后重跑"; exit 1; }
