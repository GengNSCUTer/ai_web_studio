"""迁移沙箱工具、工作区限制和提交计数。"""

import hashlib
import json
from uuid import uuid4

import sqlalchemy as sa
from alembic import op

revision = "20261208_01"
down_revision = "20261203_03"

EXECUTE = "sandbox.execute"
PREVIEW_COMMIT = "sandbox.workspace.preview_commit"
OLD_PYTHON = "sandbox.python.execute"
OLD_COMMIT = "sandbox.workspace.commit"
TOOL_KEYS = {OLD_PYTHON: EXECUTE, OLD_COMMIT: PREVIEW_COMMIT}


def upgrade():
    op.add_column("workspace_tool_settings", sa.Column("sandbox_code_enabled", sa.Boolean(),
                                                       nullable=False, server_default=sa.true()))
    op.add_column("sandbox_jobs", sa.Column("submission_kind", sa.String(16), nullable=False, server_default="approval"))
    op.add_column("sandbox_sessions", sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now()))
    bind = op.get_bind()
    # 旧会话没有创建时间，使用最后活动时间保守地计入当前窗口。
    bind.execute(sa.text("UPDATE sandbox_sessions SET created_at = last_used_at"))
    op.alter_column("sandbox_sessions", "created_at", nullable=False)
    _migrate_settings(bind)
    _migrate_jobs(bind)
    _migrate_skills(bind)


def _migrate_settings(bind):
    old_rows = bind.execute(sa.text("""SELECT project_id, tool_key, is_enabled, config_json
        FROM workspace_tool_settings WHERE tool_key IN (:python, :commit)"""),
        {"python": OLD_PYTHON, "commit": OLD_COMMIT}).mappings().all()
    for row in old_rows:
        code = row["tool_key"] == OLD_PYTHON
        bind.execute(sa.text("""INSERT INTO workspace_tool_settings
            (id, project_id, tool_key, is_enabled, sandbox_code_enabled, config_json)
            VALUES (:id, :project, :tool, :enabled, :code_enabled, :config)
            ON CONFLICT (project_id, tool_key) DO UPDATE SET
                is_enabled = workspace_tool_settings.is_enabled AND EXCLUDED.is_enabled,
                sandbox_code_enabled = workspace_tool_settings.sandbox_code_enabled AND EXCLUDED.sandbox_code_enabled,
                config_json = COALESCE(workspace_tool_settings.config_json, EXCLUDED.config_json)"""),
            {"id": str(uuid4()), "project": row["project_id"], "tool": TOOL_KEYS[row["tool_key"]],
             "enabled": code or row["is_enabled"], "code_enabled": not code or row["is_enabled"],
             "config": row["config_json"]})
    bind.execute(sa.text("DELETE FROM workspace_tool_settings WHERE tool_key IN (:python, :commit)"),
                 {"python": OLD_PYTHON, "commit": OLD_COMMIT})


def _migrate_jobs(bind):
    rows = bind.execute(sa.text("SELECT id, session_id, plan_json FROM sandbox_jobs")).mappings()
    for row in rows:
        plan = json.loads(row["plan_json"])
        kind = plan.get("kind") or next((kind for key, kind in (
            ("browser", "browser"), ("mcp", "mcp"), ("invocation", "command"), ("script_path", "script"),
        ) if key in plan), "code")
        tool = plan.get("tool_key") or {"browser": "sandbox.browser.run", "mcp": "sandbox.mcp.call"}.get(kind, EXECUTE)
        migrated_tool = TOOL_KEYS.get(tool, tool)
        if tool == OLD_PYTHON and kind not in {"code", "script"}:
            raise RuntimeError("历史沙箱执行类型和授权工具不一致，请检查迁移数据。")
        plan.update(tool_key=migrated_tool, kind=kind)
        category = "session_command" if row["session_id"] and not plan.get("task_session") and kind not in {"browser", "mcp"} else "approval"
        bind.execute(sa.text("UPDATE sandbox_jobs SET plan_json = :plan, submission_kind = :category WHERE id = :id"),
                     {"plan": _json(plan), "category": category, "id": row["id"]})


def _json(data):
    return json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _digest(snapshot):
    content = {key: value for key, value in snapshot.items() if key != "manifest_digest"}
    return hashlib.sha256(_json(content).encode("utf-8")).hexdigest()


def _rewrite_tool_keys(record):
    for field in ("tool_keys", "required_tool_keys", "optional_tool_keys", "prerequisite_tool_keys"):
        if field in record:
            record[field] = list(dict.fromkeys(TOOL_KEYS.get(key, key) for key in record[field]))
    if "optional_tool_keys" in record:
        required = set(record.get("required_tool_keys", record.get("tool_keys", [])))
        record["optional_tool_keys"] = [key for key in record["optional_tool_keys"] if key not in required]
    if isinstance(record.get("completion_contract"), dict):
        _rewrite_tool_keys(record["completion_contract"])
    if isinstance(record.get("instructions"), list):
        for old, new in TOOL_KEYS.items():
            record["instructions"] = [line.replace(old, new) for line in record["instructions"]]


def _migrate_skills(bind):
    digests = {}
    revisions = bind.execute(sa.text("""SELECT id, manifest_json, manifest_digest FROM skill_installation_revisions
        WHERE manifest_json LIKE :python OR manifest_json LIKE :commit"""),
        {"python": f"%{OLD_PYTHON}%", "commit": f"%{OLD_COMMIT}%"}).mappings().all()
    for row in revisions:
        snapshot = json.loads(row["manifest_json"])
        previous = row["manifest_digest"]
        if _digest(snapshot) != previous:
            raise RuntimeError("历史 Skill 审核快照完整性校验失败，数据库未切换。")
        _rewrite_tool_keys(snapshot)
        current = _digest(snapshot)
        if current == previous:
            continue
        digests[previous] = current
        snapshot["manifest_digest"] = current
        bind.execute(sa.text("""UPDATE skill_installation_revisions SET manifest_json = :snapshot,
            manifest_digest = :digest WHERE id = :id"""), {"snapshot": _json(snapshot), "digest": current, "id": row["id"]})
    for previous, current in digests.items():
        bind.execute(sa.text("UPDATE user_skill_installations SET manifest_digest = :current WHERE manifest_digest = :previous"),
                     {"current": current, "previous": previous})
    for table in ("plugin_releases", "plugin_publications"):
        for row in bind.execute(sa.text(f"SELECT id, manifest_json FROM {table}")).mappings():
            manifest = json.loads(row["manifest_json"])
            before = _json(manifest)
            _rewrite_tool_keys(manifest)
            for snapshot in manifest.get("skill_snapshots", {}).values():
                snapshot["digest"] = digests.get(snapshot["digest"], snapshot["digest"])
            after = _json(manifest)
            if before != after:
                bind.execute(sa.text(f"UPDATE {table} SET manifest_json = :manifest WHERE id = :id"),
                             {"manifest": after, "id": row["id"]})


def downgrade():
    raise RuntimeError("沙箱权限和 Skill 版本锁已迁移，请使用迁移前备份恢复。")
