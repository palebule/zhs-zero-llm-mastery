#!/usr/bin/env bash
# 停止由 start.sh 拉起的后台进程（server / bridge / chrome）。
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
[[ -f "${ZHS_ENV_FILE:-$ROOT/config.env}" ]] && { set -a; . "${ZHS_ENV_FILE:-$ROOT/config.env}"; set +a; }
DATA_DIR="${ZHS_DATA_DIR:-$ROOT/data}"
for n in server bridge chrome; do
  f="$DATA_DIR/$n.pid"
  [[ -f "$f" ]] && { kill "$(cat "$f")" 2>/dev/null && echo "[zhs] stopped $n"; rm -f "$f"; }
done
