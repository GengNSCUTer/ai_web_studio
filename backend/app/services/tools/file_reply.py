"""内置文件读取追问的当前回复核对。只读定位列，不改变实际调用范围。"""

from sqlalchemy import select

from app.models.project_file import ProjectFile
from app.services.evidence_validation import workspace_page_range
from app.services.tools.action_guard import ActionScope, ToolActionGuard
from app.services.tools.file_intent import parse_file_intent
from app.services.tools.file_scope import resolve_file_scope
from app.services.tools.preconditions import READ
from app.services.tools.providers.workspace_files import WorkspaceFileToolProvider
from app.services.tools.sensitive_text import contains_personal, contains_secret

FILE_FIELD = {"tool_key": READ, "argument": "file_id"}


def exact_file_reply(context, tool, field):
    """仅在相邻追问已验真后调用。无权限、不存在、不明确均省略提示。"""
    if (field != FILE_FIELD or not tool or tool.tool_key != READ or tool.provider != "workspace"
            or tool.adapter_type != "workspace_file" or tool.host_access is not None or not tool.read_only
            or not tool.enabled_by_default or tool.source_type != "local_workspace"):
        return None
    db, executor = context.service.db, context.service.executor
    reply = context.query
    limit = tool.input_schema.get("properties", {}).get("file_id", {}).get("maxLength")
    if (type(limit) is not int or not executor.action_guard.scope or not db or not executor.user_id or not executor.project_id
            or len(context.recent_messages) < 2
            or not reply or len(reply) > limit + 1 or "\x00" in reply or contains_secret(reply) or contains_personal(reply)
            or not executor.catalog.visible_for_planning(READ)
            or not executor.credential_resolver.is_tool_enabled_for_workspace(project_id=executor.project_id, tool_key=READ)):
        return None
    user, assistant = context.recent_messages[-2:]
    original = user.get("content")
    if (user.get("role") != "user" or assistant.get("role") != "assistant" or not assistant.get("content")
            or not original or original == reply):
        return None
    scope = resolve_file_scope(parse_file_intent(original), db=db, user_id=executor.user_id,
                               project_id=executor.project_id, constrain_targets=True)
    previous = ToolActionGuard(ActionScope(original, file_scope=scope))
    values = [reply]
    if reply[-1] in "。！？.!?":
        values.append(reply[:-1])
    values = [value for value in values if value and value == value.strip() and len(value) <= limit]
    query = select(ProjectFile.id, ProjectFile.file_name).where(
        ProjectFile.user_id == executor.user_id, ProjectFile.project_id == executor.project_id,
        ProjectFile.id.in_(values))
    for restriction in (scope, context.file_scope):
        if restriction:
            if restriction.ambiguous:
                return None
            query = restriction.restrict(query)
    rows = db.execute(query).all()
    if len(rows) != 1 or WorkspaceFileToolProvider.is_sensitive_file_name(rows[0].file_name):
        return None
    key = rows[0].id
    if key in values and all(guard.check(tool, {"file_id": key}).allowed for guard in (previous, executor.action_guard)):
        return key
    return None


def complete_reply_ref(file_id, sources, execution):
    """仅提示本轮完整、同一目标且仍有完整摘录的单次读取。"""
    for item in execution.get("observations", ()):
        ref = item.get("ref")
        if type(ref) is not int or not 1 <= ref <= len(sources) or not item.get("excerpt"):
            continue
        source = sources[ref - 1]
        meta = source.metadata
        page = workspace_page_range(source)
        if (page and page[0][0] == file_id and page[1:] == ((1, 0), (None, None))
                and meta.get("coverage_complete") is True and not meta.get("evidence_pretruncated")
                and not meta.get("citation_body_truncated") and item["excerpt"] == (meta.get("raw") or {}).get("content")):
            return ref
    return None
