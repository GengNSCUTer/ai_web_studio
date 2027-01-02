"""宿主验证的前置条件。描述、远端响应和插件输出都不能签发读取凭证。"""

from dataclasses import replace

from sqlalchemy import func, select

from app.models.agent_runtime import FileRevision
from app.models.project_file import ProjectFile
from app.services.tools.evidence_projection_profile import valid_projection_name
from app.services.tools.schemas import _is_sensitive_argument_key

READ = "workspace.files.read"
EDIT = "workspace.files.apply_edit"
EDIT_REQUIREMENT = {"kind": "workspace_read_revision", "file_id": "file_id", "revision_id": "expected_revision_id"}


def validate_precondition(record):
    condition = record.get("precondition", {})
    if condition == {}:
        return {}
    if (not isinstance(condition, dict) or condition.keys() != EDIT_REQUIREMENT.keys()
            or condition.get("kind") != EDIT_REQUIREMENT["kind"]
            or (record["tool_key"] == EDIT and condition != EDIT_REQUIREMENT)
            or record["tool_key"] == READ):
        raise ValueError("Invalid tool precondition")
    schema = record.get("input_schema") or {}
    adapter = record.get("adapter") or {}
    if (not isinstance(schema, dict) or schema.get("type") != "object"
            or not isinstance(schema.get("properties"), dict) or not isinstance(schema.get("required"), list)):
        raise ValueError("Invalid tool precondition schema")
    fields = condition["file_id"], condition["revision_id"]
    for key in fields:
        prop = schema["properties"].get(key) if valid_projection_name(key, field=True) else None
        if (not isinstance(prop, dict) or _is_sensitive_argument_key(key) or prop.get("type") != "string" or "default" in prop
                or key in (adapter.get("default_arguments") or {}) or key in (adapter.get("fixed_arguments") or {})):
            raise ValueError("Invalid tool precondition argument")
    if fields[0] == fields[1] or fields[0] not in schema["required"]:
        raise ValueError("Invalid tool precondition mapping")
    return dict(condition)


def planner_conditions(candidates):
    visible = {item["tool_key"] for item in candidates}
    conditions = {}
    for item in candidates:
        if condition := item.get("precondition"):
            conditions[item["tool_key"]] = dict(condition)
            if READ in visible:
                conditions[item["tool_key"]]["verify_with"] = READ
    return conditions


def current_revision_hash(db, executor, resolver, catalog, call, condition):
    """仅查当前已建版本，不补建基线。失权与可通过重新读取补齐的缺口分开处理。"""
    from app.services.research_scope import check_execution
    from app.services.tools.providers.workspace_files import WorkspaceFileToolProvider

    file_id = call.arguments.get(condition["file_id"])
    revision_id = call.arguments.get(condition["revision_id"])
    reader = catalog.get_or_none(READ)
    guard = executor.action_guard
    read = replace(call, tool_key=READ, arguments={"file_id": file_id})
    if (not db or not executor.user_id or not executor.project_id or not file_id
            or not reader or reader.adapter_type != "workspace_file" or reader.host_access is not None
            or not reader.enabled_by_default or not catalog.visible_for_planning(READ)
            or not resolver.is_tool_enabled_for_workspace(project_id=executor.project_id, tool_key=READ)
            or (guard.scope and guard.scope.skill_key and READ not in guard.scope.confirmed_tool_keys)
            or not guard.check(reader, read.arguments).allowed or not check_execution(db, executor, read, replay=True)):
        raise PermissionError
    query = (select(ProjectFile.file_name, FileRevision.id, FileRevision.content_hash,
                    func.coalesce(ProjectFile.parsed_text, "") == FileRevision.parsed_text)
             .select_from(ProjectFile).outerjoin(FileRevision, FileRevision.project_file_id == ProjectFile.id)
             .where(ProjectFile.id == file_id, ProjectFile.user_id == executor.user_id,
                    ProjectFile.project_id == executor.project_id)
             .order_by(FileRevision.revision_number.desc()).limit(1))
    if guard.scope and guard.scope.file_scope:
        query = guard.scope.file_scope.restrict(query)
    current = db.execute(query).first()
    if not current or WorkspaceFileToolProvider.is_sensitive_file_name(current[0]):
        raise PermissionError
    return current[2] if revision_id and current[1] == revision_id and current[3] else None
