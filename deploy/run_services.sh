#!/usr/bin/env bash
set -euo pipefail
export AIWS_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
export AIWS_PYTHON="${AIWS_PYTHON:-$AIWS_ROOT/backend/.venv/bin/python}"
export AIWS_NPM="${AIWS_NPM:-$(command -v npm)}"
export AIWS_FRONTEND_PORT="${AIWS_FRONTEND_PORT:-32008}"
export AIWS_RUN_DIR="${AIWS_RUN_DIR:-$AIWS_ROOT/.runtime}"
export AIWS_MANAGE_SANDBOX="${AIWS_MANAGE_SANDBOX:-false}"
export AIWS_MANAGE_REDIS="${AIWS_MANAGE_REDIS:-false}"
export AIWS_REDIS_BIN="${AIWS_REDIS_BIN:-redis-server}"
export AIWS_REDIS_PORT="${AIWS_REDIS_PORT:-36379}"
# 个人网关凭据仅由专用启动器加载，禁止传给其他托管进程。
unset AIWS_OPENCLAW_API_KEY AIWS_FEISHU_APP_SECRET AIWS_FEISHU_APP_ID
# 切换时保留原启动偏好，回退后仍可按旧配置自动启动。
export AIWS_PERSONAL_AUTOSTART="$AIWS_RUN_DIR/personal-autostart.ini"
if [[ "${AIWS_LEGACY_EXECUTION-1}" != 1 ]]; then
    export AIWS_PERSONAL_AUTOSTART=/dev/null
    unset AIWS_OPENCLAW_URL AIWS_OPENCLAW_TOKEN AIWS_STUDIO_BRIDGE_URL AIWS_STUDIO_BRIDGE_TOKEN AIWS_FEISHU_OPEN_ID
    if [[ "${1:-}" == personal-autostart && "${2:-}" == true ]]; then
        echo "旧执行已停用，不能开启旧进程自启动" >&2
        exit 2
    fi
fi
umask 077
mkdir -p "$AIWS_RUN_DIR"
mkdir -p "$AIWS_RUN_DIR/redis"
if [[ "${1:-}" == "personal-autostart" ]]; then
    case "${2:-}" in
        true|false) ;;
        *) echo "用法: $0 personal-autostart true|false" >&2; exit 2 ;;
    esac
    config="$(mktemp "$AIWS_RUN_DIR/personal-autostart.XXXXXX")"
    for program in openclaw-gateway personal-agent-worker; do
        printf '[program:%s]\nautostart=%s\n' "$program" "$2" >> "$config"
    done
    mv "$config" "$AIWS_RUN_DIR/personal-autostart.ini"
    exit
fi
if [[ "${1:-}" == "ctl" ]]; then
    shift
    exec "$AIWS_PYTHON" -m supervisor.supervisorctl -c "$AIWS_ROOT/deploy/supervisord.conf" "$@"
fi
exec "$AIWS_PYTHON" -m supervisor.supervisord -n -c "$AIWS_ROOT/deploy/supervisord.conf"
