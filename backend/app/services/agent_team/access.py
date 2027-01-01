"""每次向父规划器或其他成员披露历史定位前，按本轮范围和当前文件版本重新核权。"""

from sqlalchemy import select

from app.models.agent_runtime import FileRevision
from app.models.project_file import ProjectFile
from app.services.tool_invocation_runtime import InvocationRuntimeError, ToolInvocationRuntime
from app.services.tools.schemas import ExternalSource


class Denied(Exception):
    """执行成员或披露范围已失效。"""


_TOOLS = {"workspace_file_" + op: "workspace.files." + op for op in ("list", "search", "read")}


def verify_locators(db, run, catalog, locators, scope):
    if not locators:
        return
    denied = InvocationRuntimeError("artifact_scope_changed", "团队资料或读取权限已变化。")
    knowledge = [ref for ref in locators if ref.get("kind") == "knowledge_chunk"]
    if knowledge:
        from app.services.agent_team.knowledge import resolve
        try:
            resolve(db, run, knowledge)
        except Denied as exc:
            raise denied from exc
        locators = [ref for ref in locators if ref.get("kind") != "knowledge_chunk"]
        if not locators:
            return
    keys = {"workspace.files.read"}
    revisions = {}
    for ref in locators:
        key = _TOOLS.get(ref.get("kind"))
        if not key or not ref.get("file_id") or not ref.get("revision_id"):
            raise denied
        keys.add(key)
        if revisions.setdefault(ref["revision_id"], ref["file_id"]) != ref["file_id"]:
            raise denied
    for key in keys:
        tool = catalog.get_or_none(key)
        if (not tool or not tool.read_only or tool.provider != "workspace" or tool.adapter_type != "workspace_file"
                or tool.source_type != "local_workspace" or not tool.enabled_by_default or not catalog.visible_for_planning(key)):
            raise denied
    # 引用只存 ID 和区间，校验需要的摘要从原修订取，不传给模型。
    files = []
    rows = db.execute(select(FileRevision.id, FileRevision.content_hash, ProjectFile.id, ProjectFile.file_name)
        .join(ProjectFile, ProjectFile.id == FileRevision.project_file_id)
        .where(FileRevision.id.in_(revisions), ProjectFile.user_id == run.user_id, ProjectFile.project_id == run.project_id))
    for revision, digest, file_id, name in rows:
        entry = dict(file_id=file_id, revision_id=revision, content_hash=digest, file_name=name)
        if revisions[revision] != file_id or scope and not scope.permits(entry):
            raise denied
        files.append(entry)
    if len(files) != len(revisions):
        raise denied
    source = ExternalSource("workspace_file_list", "workspace", "", "", metadata={"raw": {"files": files}})
    ToolInvocationRuntime.validate_sources(db, run, [source], check_revision=True)
