#!/usr/bin/env bash
set -euo pipefail
if [[ "${AIWS_LEGACY_EXECUTION-1}" != 1 && "${1:-}" == start ]]; then
  echo "旧执行已停用" >&2
  exit 1
fi
umask 077
here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
root="$(cd "$here/../.." && pwd)"
runtime="${AIWS_RUN_DIR:-$root/.runtime}"
state="$runtime/personal-openclaw"
secrets="$runtime/personal-gateway.env"
mkdir -p "$state/home" "$state/tmp"
chmod 700 "$state"
cd "$state"

case "${1:-}" in
  install)
    npm install --prefix "$state" --ignore-scripts --no-audit --no-fund --save-exact \
      node-linux-x64@24.24.0 openclaw@2026.12.17 @openclaw/feishu@2026.12.17
    exit
    ;;
  start|validate) ;;
  *) echo "用法: $0 install|validate|start" >&2; exit 2 ;;
esac
if [[ ! -f "$secrets" || -L "$secrets" || ! -O "$secrets" || "$(stat -c %a "$secrets")" != 600 ]]; then
  echo "需要当前用户拥有的 0600 文件 $secrets" >&2
  exit 1
fi
# Python 仅在启动时读取指定的模型设置，替换进程时不继承后端环境。
exec "${AIWS_PYTHON:-$root/backend/.venv/bin/python}" "$here/launch.py" "$secrets" "$1"
