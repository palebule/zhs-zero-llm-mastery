#!/usr/bin/env bash
# 一键启动：题库后端 + CDP 动作桥 + Chrome(CDP) [+ OCS 模式/重置/跳转]。macOS / Linux 通用。
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
ENV_FILE="${ZHS_ENV_FILE:-$ROOT/config.env}"
if [[ -f "$ENV_FILE" ]]; then
  set -a; . "$ENV_FILE"; set +a
fi

MODE="local"; RESET="0"; TARGET_URL=""
for arg in "$@"; do
  case "$arg" in
    --mode=*) MODE="${arg#--mode=}" ;;
    --reset)  RESET="1" ;;
    --url=*)  TARGET_URL="${arg#--url=}" ;;
    http://*|https://*) TARGET_URL="$arg" ;;
    -h|--help)
      cat <<'EOF'
用法: scripts/start.sh [--mode=local|hybrid] [--reset] [--url=<课程URL>]
  --mode=local   默认：仅启用 OCS「本地题库」，禁用千问/豆包/DeepSeek（需设置 ZHS_OCS_UUID）
  --mode=hybrid  本地题库 + 千问 兜底
  --reset        重置当前课程的 attempts / 非 noquiz skip / retryPass / _reported / cur
  --url=<URL>    打开/跳转到指定课程 URL（形如 .../singleCourse/knowledgeStudy/<课程ID>/<班级ID>）
配置：复制 config.example.env 为 config.env 后修改（见 README）。
EOF
      exit 0 ;;
    *) echo "[zhs] 未知参数: $arg" >&2; exit 1 ;;
  esac
done
[[ "$MODE" == "local" || "$MODE" == "hybrid" ]] || { echo "[zhs] 无效 --mode=$MODE" >&2; exit 1; }

HOST="${ZHS_HOST:-127.0.0.1}"
PORT="${ZHS_PORT:-5100}"
CDP_PORT="${ZHS_CDP_PORT:-9222}"
DATA_DIR="${ZHS_DATA_DIR:-$ROOT/data}"
mkdir -p "$DATA_DIR"
export ZHS_DATA_DIR="$DATA_DIR" ZHS_HOST="$HOST" ZHS_PORT="$PORT" ZHS_CDP_PORT="$CDP_PORT" ZHS_CDP_URL="http://127.0.0.1:$CDP_PORT"

# Python 解释器：ZHS_PYTHON > 仓库 .venv > python3
if [[ -n "${ZHS_PYTHON:-}" ]]; then PY_BIN="$ZHS_PYTHON"
elif [[ -x "$ROOT/.venv/bin/python" ]]; then PY_BIN="$ROOT/.venv/bin/python"
else PY_BIN="$(command -v python3 || true)"; fi
[[ -n "$PY_BIN" ]] || { echo "[zhs] 找不到 python3（需要 3.10+）" >&2; exit 1; }
"$PY_BIN" -c 'import flask, websocket' 2>/dev/null || { echo "[zhs] 缺少依赖，请先: $PY_BIN -m pip install -r $ROOT/server/requirements.txt" >&2; exit 1; }

up() { curl -sf "$1" >/dev/null 2>&1; }
bg() { # bg <name> <cmd...>  后台启动并写 pid / 日志
  local name="$1"; shift
  nohup "$@" >>"$DATA_DIR/$name.out.log" 2>&1 &
  echo $! >"$DATA_DIR/$name.pid"
}

# 1. 题库服务
if ! up "http://$HOST:$PORT/health"; then
  echo "[zhs] 启动题库服务 http://$HOST:$PORT ..."
  bg server "$PY_BIN" "$ROOT/server/server_simple.py"
  for _ in $(seq 1 40); do up "http://$HOST:$PORT/health" && break; sleep 0.5; done
fi
up "http://$HOST:$PORT/health" || { echo "[zhs] 题库服务启动失败，见 $DATA_DIR/server.out.log" >&2; exit 1; }

# 2. Chrome（带 CDP 与 ScriptCat 扩展）
find_chrome() {
  [[ -n "${ZHS_CHROME_BIN:-}" ]] && { echo "$ZHS_CHROME_BIN"; return; }
  local c
  for c in \
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome" \
    "/Applications/Chromium.app/Contents/MacOS/Chromium" \
    "$(command -v google-chrome 2>/dev/null || true)" \
    "$(command -v google-chrome-stable 2>/dev/null || true)" \
    "$(command -v chromium 2>/dev/null || true)" \
    "$(command -v chromium-browser 2>/dev/null || true)"; do
    [[ -n "$c" && -x "$c" ]] && { echo "$c"; return; }
  done
}
CHROME_WAS_RUNNING="1"
if ! up "http://127.0.0.1:$CDP_PORT/json/version"; then
  CHROME_WAS_RUNNING="0"
  CHROME_BIN="$(find_chrome || true)"
  [[ -n "$CHROME_BIN" ]] || { echo "[zhs] 未找到 Chrome，请设置 ZHS_CHROME_BIN，或自行用 --remote-debugging-port=$CDP_PORT 启动" >&2; exit 1; }
  PROFILE="${ZHS_CHROME_PROFILE:-$DATA_DIR/chrome-profile}"
  mkdir -p "$PROFILE"
  ARGS=(--user-data-dir="$PROFILE" --remote-debugging-port="$CDP_PORT"
        --no-first-run --no-default-browser-check
        --disable-background-timer-throttling --disable-renderer-backgrounding --disable-backgrounding-occluded-windows)
  if [[ -n "${ZHS_SCRIPTCAT_EXT_DIR:-}" ]]; then   # 仅 Chrome for Testing / Chromium 支持命令行加载解压扩展
    ARGS+=(--load-extension="$ZHS_SCRIPTCAT_EXT_DIR" --disable-extensions-except="$ZHS_SCRIPTCAT_EXT_DIR")
  fi
  [[ "$(uname -s)" == "Linux" && "$(id -u)" == "0" ]] && ARGS+=(--no-sandbox)
  echo "[zhs] 启动 Chrome (CDP $CDP_PORT, profile=$PROFILE) ..."
  bg chrome "$CHROME_BIN" "${ARGS[@]}" "${TARGET_URL:-https://ai-smart-course-student-pro.zhihuishu.com/}"
  for _ in $(seq 1 40); do up "http://127.0.0.1:$CDP_PORT/json/version" && break; sleep 0.5; done
fi
up "http://127.0.0.1:$CDP_PORT/json/version" || { echo "[zhs] Chrome CDP $CDP_PORT 未就绪" >&2; exit 1; }

# 3. CDP 动作桥（isTrusted 点击/输入）
if [[ -f "$DATA_DIR/bridge.pid" ]] && kill -0 "$(cat "$DATA_DIR/bridge.pid")" 2>/dev/null; then
  :
else
  echo "[zhs] 启动动作桥 (CDP $CDP_PORT) ..."
  bg bridge "$PY_BIN" "$ROOT/server/ocs_bridge_daemon.py" "$CDP_PORT"
  sleep 1
fi

# 4. OCS 模式 / 重置 / 跳转
if [[ "$CHROME_WAS_RUNNING" == "1" || "$RESET" == "1" || -n "${ZHS_OCS_UUID:-}" ]]; then
  "$PY_BIN" "$ROOT/scripts/ocs_control.py" "$MODE" "$RESET" "$TARGET_URL" "$CHROME_WAS_RUNNING" || echo "[zhs] ocs_control 失败（可忽略，如未使用 ScriptCat 内的 OCS）" >&2
fi

echo -n "[zhs] bank_stats: ";    curl -sf "http://$HOST:$PORT/bank_stats"    || echo "unavailable"; echo
echo -n "[zhs] course_status: "; curl -sf "http://$HOST:$PORT/course_status" || echo "unavailable"; echo
