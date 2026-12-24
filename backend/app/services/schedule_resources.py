"""计划、历史移交和只读分析共享的资料范围与原件校验。"""

from pathlib import Path

from sqlalchemy import select

from app.models.project import Project
from app.models.project_file import ProjectFile
from app.services.document_delivery_service import DocumentDeliveryService
from app.services.tools.credentials import ToolCredentialResolver
from app.services.tools.providers.workspace_files import WorkspaceFileToolProvider as Files
from app.services.tools.public_research import public_url


def require(condition, message="操作或参数不在任务授权范围内"):
    if not condition:
        raise ValueError(message)


def validate_resources(db, *, user_id, project_id, file_ids, urls, report_file_id):
    require(all(public_url(url) for url in urls), "仅允许无凭据的公开 HTTP(S) 地址")
    if project_id:
        require(db.scalar(select(Project.id).filter_by(user_id=user_id, id=project_id)), "工作区不可用")
    ids = set(file_ids)
    if report_file_id:
        ids.add(report_file_id)
    if not ids:
        return
    require(project_id, "请先选择工作区")
    rows = db.execute(select(ProjectFile.id, ProjectFile.file_name).filter_by(
        user_id=user_id, project_id=project_id).where(ProjectFile.id.in_(ids))).all()
    require(len(rows) == len(ids) and not any(Files.is_sensitive_file_name(n) for _, n in rows),
            "文件不属于当前工作区、已删除或涉及敏感内容")
    if report_file_id:
        require(Path(dict(rows)[report_file_id]).suffix.lower() == ".md", "报告目标必须为已有 Markdown 文件")


def check_enabled(db, task, key):
    resolver = ToolCredentialResolver(db)
    require(resolver.is_tool_enabled_for_workspace(project_id=task.project_id, tool_key=key),
            "工作区已禁用该工具")
    if key == "workspace.files.apply_edit":
        require(resolver.get_workspace_permission_mode(project_id=task.project_id) != "read_only", "工作区只读")


def matches_original(db, task, file, text):
    """只有精确匹配原件的文本能作为全文。"""
    original = DocumentDeliveryService(db).resolve_download_path(
        user_id=task.user_id, project_id=task.project_id, file_id=file.id)
    raw = text.encode("utf-8")
    try:
        return bool(original and original[1].stat().st_size == len(raw) and original[1].read_bytes() == raw)
    except OSError:
        return False
