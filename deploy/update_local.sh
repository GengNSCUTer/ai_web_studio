#!/usr/bin/env bash
# 本机专用。只切换已推送的提交，沿用原用户服务、Redis、数据目录和端口。
set -euo pipefail
umask 077
source_root=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd -P)
cd "$source_root"
main_root=$(cd "$(git rev-parse --git-common-dir)/.." && pwd -P)
root=${AIWS_LOCAL_ROOT:-$main_root}
[[ $(cd "$root" && pwd -P) == "$main_root" ]] || { echo '目标不是本仓库主工作树' >&2; exit 1; }
root=$main_root
pg_bin=${AIWS_PG_BIN:-$(dirname "$root")/conda_envs/pgvector_runtime/bin}
[[ $# == 1 && $1 =~ ^[0-9a-f]{40}$ ]] || { echo '用法 bash deploy/update_local.sh <已验证 master 完整提交号>' >&2; exit 2; }
target=$1
cd "$root"
run=$root/.runtime
venv=$run/python311-agent
python=$venv/bin/python
exec 9>"$run/update-local.lock"
flock -n 9 || { echo '另一次发布正在进行' >&2; exit 1; }

fail() { echo "$*" >&2; exit 1; }
# 应用命令只读本机配置，避免误用联调终端的数据库或功能开关。
app() {
    env -i HOME="$HOME" PATH="$PATH" AIWS_PYTHON="$python" AIWS_RUN_DIR="$run" \
        PYTHONPATH="$root/backend" PYTHONDONTWRITEBYTECODE=1 "$@"
}
ctl() { app bash deploy/run_services.sh ctl "$@"; }
check_git() {
    [[ $(git rev-parse refs/heads/master) == "$target" && $(git rev-parse refs/remotes/origin/master) == "$target" ]] || fail '请核对已验证并推送的 master'
    [[ $(git rev-parse HEAD) == "$old" && -z $(git status --porcelain) ]] || fail '运行目录有变动，请先核对'
    [[ -z $(git branch --show-current) || $(git branch --show-current) == master ]] || fail '运行目录所在分支不正确'
    git merge-base --is-ancestor HEAD "$target"
    git diff --exit-code --quiet HEAD "$target" -- deploy/supervisord.conf deploy/run_services.sh || fail '托管配置变化，请按手册更新原单元'
    for file in deploy/update_local.sh deploy/local_release.py; do
        git show "$target:$file" | cmp - "$source_root/$file" || fail '发布脚本与目标版本不一致'
    done
}
old=$(git rev-parse HEAD)
check_git
pid=$(systemctl --user show aiws.service -p MainPID --value)
[[ $pid =~ ^[1-9][0-9]*$ && $pid == "$(cat "$run/supervisord.pid")" && $pid == "$(ctl pid)" ]] || fail '用户单元与托管实例不匹配'
for entry in AIWS_ROOT="$root" AIWS_RUN_DIR="$run" AIWS_PYTHON="$python" AIWS_NPM="$(command -v npm)" AIWS_FRONTEND_PORT=32008; do
    grep -Fxzq "$entry" "/proc/$pid/environ" || fail '托管实例路径或端口不匹配'
done
if grep -zqE '^(POSTGRES_.*|UPLOAD_DIR|KNOWLEDGE_INDEX_DIR|AIWS_CODE_VERSION)=' "/proc/$pid/environ"; then
    fail '用户单元覆盖了应用配置，请人工核对'
fi
[[ -x $pg_bin/pg_restore && -x $pg_bin/pg_dump && -f backend/.env && -f frontend/.env.local && -s frontend/.next/BUILD_ID && -d frontend/node_modules ]]
[[ $(node -p 'process.versions.node.split(".")[0]') == 24 ]] || fail '请使用托管服务的 Node.js 24'
roles=(frontend backend agent-worker knowledge-worker memory-worker summary-worker sandbox-worker)
inspect() { app "$python" "$source_root/deploy/local_release.py" "$@"; }
ctl status
live=$(inspect before)
echo "运行版本 $live，磁盘版本 $old，目标 $target"
git merge-base --is-ancestor "$live" "$target"
stage=$(mktemp -d "$run/release-${target:0:12}.XXXXXXXX")
backup="$HOME/aiws-backups/${stage##*/}"
mkdir -p "$HOME/aiws-backups"
[[ -w $HOME/aiws-backups && ! -e $backup ]]
echo "候选目录 $stage，备份 $backup"
printf '%s\n' "$live" "$old" "$target" "$backup" > "$stage/versions"
printf '%s\n' "$root/backend/.env" "$root/frontend/.env.local" "$run/opensandbox-worker.env" >> "$stage/versions"
mkdir "$stage/previous"
git archive "$target" frontend backend/requirements.txt deploy/requirements.txt deploy/constraints-py311.txt | tar -x -C "$stage"
"$python" -I -m venv "$stage/venv"
next_python=$stage/venv/bin/python
"$next_python" -I -m pip install --disable-pip-version-check -r "$stage/backend/requirements.txt" \
    -r "$stage/deploy/requirements.txt" -c "$stage/deploy/constraints-py311.txt"
"$next_python" -I -m pip check
(
    cd "$stage/frontend"
    npm ci --no-audit --no-fund
    ln -s "$root/frontend/.env.local" .env.local
    trap 'unlink .env.local' EXIT
    npm run build
    test -s .next/BUILD_ID
)
check_git
[[ $pid == "$(ctl pid)" && $live == "$(inspect before)" ]] || fail '准备时实例或运行版本改变'
ctl status
# 开始停写后，故障时保留现场。尤其不能在迁移后自动启动旧代码。
phase=停写
on_exit() {
    local result=$?
    (( result != 0 )) || return 0
    echo "发布在 $phase 阶段中止，请检查 ctl status 和 $stage/versions，按部署手册恢复。备份位置 $backup" >&2
    # 主工作树可能已提前提交，只有原磁盘代码仍匹配旧进程时才可恢复。
    if [[ $phase == 备份 && $live == "${old:0:12}" && $pid == "$(ctl pid)" &&
          $old == "$(git rev-parse HEAD)" && -z $(git status --porcelain) ]]; then
        ctl start sandbox-worker knowledge-worker memory-worker summary-worker agent-worker backend frontend
        ctl status
    fi
}
trap on_exit EXIT
ctl stop "${roles[@]}"
phase=备份
inspect stopped
app "$python" deploy/data_backup.py backup "$backup" --pg-bin "$pg_bin" --require-stopped
"$pg_bin/pg_restore" --list "$backup/database.dump" >/dev/null
check_git
phase=切换
if [[ $old != "$target" ]]; then
    git switch --detach --no-overwrite-ignore "$target"
fi
mv "$venv" "$stage/previous/python311-agent"
ln -s "$stage/venv" "$venv"
for dir in node_modules .next; do
    mv "frontend/$dir" "$stage/previous/$dir"
    mv "$stage/frontend/$dir" "frontend/$dir"
done
phase=迁移
app "$python" -m scripts.migrate_database upgrade --backup-dir "$backup"
app "$python" -m scripts.migrate_database check
phase=启动
ctl start sandbox-worker knowledge-worker memory-worker summary-worker agent-worker backend frontend
phase=验证
ctl status
schema=$(inspect after)
app "$python" deploy/check_services.py --expect-code "${target:0:12}" --expect-schema "$schema" --expect-legacy-disabled
echo "已部署 $target，数据库 $schema，回退材料 $stage/previous，备份 $backup"
