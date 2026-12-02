#!/usr/bin/env bash
set -euo pipefail
umask 077
config="${AIWS_OPENSANDBOX_WORKER_ENV:-$AIWS_RUN_DIR/opensandbox-worker.env}"
if [[ ! -f "$config" || -L "$config" || ! -O "$config" || "$(stat -c '%a' -- "$config")" != 600 ]]; then
    printf '%s\n' '请配置当前 Worker 所有的 0600 OpenSandbox 环境文件。' >&2
    exit 2
fi
set -a
source "$config"
set +a
exec "$AIWS_PYTHON" -m scripts.run_sandbox_worker
