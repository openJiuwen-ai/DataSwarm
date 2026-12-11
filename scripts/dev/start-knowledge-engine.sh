#!/usr/bin/env bash
# 数据知识引擎的启动脚本：start | stop | status
#
# 数据知识引擎是一个独立的进程，默认只监听本机地址，默认端口 30003。
# 页面直接请求引擎（不经过 web 进程转发）；命令行 dwcli 也可以直接连引擎。
# 要让其他机器上的浏览器直接访问引擎，把监听地址改成对外的地址（例如 0.0.0.0），并开放端口。
# 引擎的接口目前没有登录校验，对外开放之前要先确认只有可信的网络能访问到这个端口。
# 开发环境和正式环境都用这个脚本启动引擎。
#
# 可以不设置的环境变量：
#   DATASWARM_ENGINE_PORT      监听端口，默认 30003
#   DATASWARM_ENGINE_HOST      监听地址，默认 127.0.0.1（只监听本机）
#   JIUWENSWARM_DATA_DIR       数据目录，默认 ~/.dataswarm（与基座共用同一个数据目录）
#   DATASWARM_PYTHON           启动引擎用的 Python 解释器。不设置时依次找：仓库的虚拟环境、PATH 上的 python
#   技能由引擎 Python 启动流程自动同步，直接运行模块与本脚本行为一致。
#
# 用法：
#   ./start-knowledge-engine.sh start    启动引擎；已经在运行时直接返回
#   ./start-knowledge-engine.sh stop     停止引擎
#   ./start-knowledge-engine.sh status   查看引擎是否在运行
set -uo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/../.." && pwd)"
ENGINE_PORT="${DATASWARM_ENGINE_PORT:-30003}"
export JIUWENSWARM_DATA_DIR="${JIUWENSWARM_DATA_DIR:-$HOME/.dataswarm}"
export DATASWARM_ENGINE_PORT="$ENGINE_PORT"
# 向量库（faiss）链接的 OpenBLAS 默认按 CPU 核数预分配缓冲区，Windows 上可能分配失败、进程直接崩溃，
# 这里限制为单线程。使用向量库的代码在引擎进程里，所以设在这里；显式设置优先。
export OPENBLAS_NUM_THREADS="${OPENBLAS_NUM_THREADS:-1}"
LOG_DIR="$JIUWENSWARM_DATA_DIR/logs"
OUT_LOG="$LOG_DIR/knowledge-engine.out.log"
PID_FILE="$JIUWENSWARM_DATA_DIR/run/knowledge-engine.pid"
# 健康检查用的地址：监听 0.0.0.0 或 :: 时，本机地址可以访问到；监听具体地址时，要用那个地址
health_url() {
  local host="${DATASWARM_ENGINE_HOST:-127.0.0.1}"
  if [[ "$host" == "0.0.0.0" || "$host" == "::" ]]; then host="127.0.0.1"; fi
  echo "http://$host:$ENGINE_PORT/healthz"
}
ENV_FILE="$JIUWENSWARM_DATA_DIR/config/.env"

is_windows() { [[ "$(uname -s)" == CYGWIN* || "$(uname -s)" == MINGW* || "$(uname -s)" == MSYS* ]]; }

health_code() { curl -s -m 3 -o /dev/null -w "%{http_code}" "$(health_url)" 2>/dev/null || echo 000; }

# 启动引擎用的 Python 解释器
find_python() {
  if [[ -n "${DATASWARM_PYTHON:-}" ]]; then echo "$DATASWARM_PYTHON"; return 0; fi
  local candidate
  for candidate in "$REPO_ROOT/.venv/Scripts/python.exe" "$REPO_ROOT/.venv/bin/python"; do
    if [[ -x "$candidate" ]]; then echo "$candidate"; return 0; fi
  done
  command -v python3 || command -v python
}

# 进程是否还在。Windows 上用 tasklist：Git Bash 的 kill -0 认不出 Windows 的进程号
process_alive() {
  if is_windows; then
    tasklist //FI "PID eq $1" 2>/dev/null | grep -q "$1"
  else
    kill -0 "$1" 2>/dev/null
  fi
}

# 加载数据目录下的 .env：只在环境变量还没有设置时导出，已经设置的值优先。
# 逐行读取 KEY=VALUE，去掉成对的引号，值不做 shell 展开。
load_env_file() {
  [[ -f "$ENV_FILE" ]] || return 0
  local line key value loaded=0
  while IFS= read -r line || [[ -n "$line" ]]; do
    line="${line%$'\r'}"
    [[ -z "${line// }" || "$line" == \#* || "$line" != *=* ]] && continue
    key="${line%%=*}"
    value="${line#*=}"
    if [[ ${#value} -ge 2 && "${value:0:1}" == '"' && "${value: -1}" == '"' ]]; then
      value="${value:1}"; value="${value%?}"
    elif [[ ${#value} -ge 2 && "${value:0:1}" == "'" && "${value: -1}" == "'" ]]; then
      value="${value:1}"; value="${value%?}"
    fi
    if [[ -z "${!key+x}" ]]; then
      export "$key=$value"
      loaded=$((loaded + 1))
    fi
  done < "$ENV_FILE"
  echo "  已加载 $ENV_FILE（导出 ${loaded} 个还没有设置的变量）"
}

start_engine() {
  if [[ "$(health_code)" == "200" ]]; then
    echo "数据知识引擎已经在运行（端口 $ENGINE_PORT）"
    return 0
  fi
  local python
  python="$(find_python)" || { echo "找不到可以用的 Python，请设置 DATASWARM_PYTHON" >&2; return 1; }
  [[ -x "$python" ]] || command -v "$python" >/dev/null 2>&1 || {
    echo "找不到可以用的 Python：$python。请设置 DATASWARM_PYTHON" >&2; return 1; }
  mkdir -p "$LOG_DIR" "$JIUWENSWARM_DATA_DIR/run"
  load_env_file
  # 建表脚本：从源码目录启动时，用仓库里最新的 deploy/schema。
  # 数据目录里有一份运行时副本，它可能过期（缺后来新增的表），引擎建表时会缺表。
  # 已经设置了 JIUWENSWARM_DEPLOY_SCHEMA_DIR 时不覆盖。
  if [[ -z "${JIUWENSWARM_DEPLOY_SCHEMA_DIR:-}" && -d "$REPO_ROOT/deploy/schema/ddl" ]]; then
    export JIUWENSWARM_DEPLOY_SCHEMA_DIR="$REPO_ROOT/deploy/schema"
  fi
  # 在子 shell 里放到后台启动：脚本退出后引擎继续运行。输出写到日志文件。
  (
    cd "$REPO_ROOT" || exit 1
    PYTHONPATH="${REPO_ROOT}${PYTHONPATH:+:$PYTHONPATH}" \
      nohup "$python" -m dataswarm.knowledge.service --host "${DATASWARM_ENGINE_HOST:-127.0.0.1}" --port "$ENGINE_PORT" \
      >> "$OUT_LOG" 2>&1 < /dev/null &
  )
  echo "  正在启动数据知识引擎（端口 $ENGINE_PORT）..."
  local i code
  for i in $(seq 1 60); do
    code="$(health_code)"
    if [[ "$code" == "200" ]]; then
      echo "数据知识引擎已启动（用时 ${i} 秒）：$(health_url)"
      echo "  日志：$LOG_DIR/knowledge-engine.log"
      return 0
    fi
    sleep 1
  done
  echo "数据知识引擎在 60 秒内没有就绪。最近的输出：" >&2
  tail -n 20 "$OUT_LOG" >&2 2>/dev/null
  return 1
}

stop_engine() {
  local pid=""
  if [[ -f "$PID_FILE" ]]; then
    pid="$(tr -d '[:space:]' < "$PID_FILE")"
  fi
  if [[ -z "$pid" ]] || ! process_alive "$pid"; then
    # 没有进程号文件，或者文件里记录的进程已经退出
    if [[ "$(health_code)" == "200" ]]; then
      echo "数据知识引擎在运行，但找不到它的进程号（$PID_FILE）。请手动结束占用端口 $ENGINE_PORT 的进程。" >&2
      return 1
    fi
    rm -f "$PID_FILE"
    echo "数据知识引擎没有在运行"
    return 0
  fi
  if is_windows; then
    taskkill //PID "$pid" //T //F >/dev/null 2>&1
  else
    kill "$pid" 2>/dev/null
    local i
    for i in $(seq 1 15); do
      process_alive "$pid" || break
      sleep 1
    done
    if process_alive "$pid"; then kill -9 "$pid" 2>/dev/null; fi
  fi
  rm -f "$PID_FILE"
  echo "数据知识引擎已停止"
}

status_engine() {
  local code pid=""
  code="$(health_code)"
  [[ -f "$PID_FILE" ]] && pid="$(tr -d '[:space:]' < "$PID_FILE")"
  if [[ "$code" == "200" ]]; then
    echo "数据知识引擎：运行中（端口 $ENGINE_PORT${pid:+，进程号 $pid}）"
  else
    echo "数据知识引擎：未运行（端口 $ENGINE_PORT 没有响应）"
  fi
}

case "${1:-}" in
  start)  start_engine ;;
  stop)   stop_engine ;;
  status) status_engine ;;
  *)
    echo "用法：$0 start | stop | status"
    exit 2
    ;;
esac
