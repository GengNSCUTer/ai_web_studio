"""由用户选定已有文本文件，复用工作区变更审批和修订。"""

from pathlib import Path

from sqlalchemy import select

from app.core.config import settings
from app.models.chat_run import ChatRun
from app.models.project_file import ProjectFile
from app.services.artifact_delivery_service import ArtifactDeliveryError, artifact_payload, private_artifact
from app.services.tools.credentials import ToolCredentialResolver
from app.services.tools.providers.workspace_files import WorkspaceFileToolProvider
from app.services.workspace_artifact_delivery import publish_private_file
from app.services.workspace_file_provenance import ensure_current_revision


def may_replace(db, project_id):
    resolver = ToolCredentialResolver(db)
    return (project_id and resolver.get_workspace_permission_mode(project_id=project_id) != "read_only"
            and all(resolver.is_tool_enabled_for_workspace(project_id=project_id, tool_key=key)
                    for key in ("workspace.files.read", "workspace.files.apply_edit")))


def target_bytes_match(db, item):
    from app.services.document_delivery_service import DocumentDeliveryService

    resolved = DocumentDeliveryService(db).resolve_download_path(user_id=item.user_id,
        project_id=item.project_id, file_id=item.id)
    if not resolved:
        return False
    path = resolved[1]
    root = Path(settings.upload_dir).resolve()
    expected = (item.parsed_text or "").encode()
    if (path != root / item.storage_key or path.parent not in {root / item.user_id,
            root / item.user_id / "project_documents" / item.project_id} or path.stat().st_size != len(expected)):
        return False
    with path.open("rb") as handle:
        return handle.read(len(expected) + 1) == expected


def _replacement(db, user_id, artifact_id, target_id):
    artifact = private_artifact(db, user_id, artifact_id)
    chat = db.get(ChatRun, artifact.chat_run_id, populate_existing=True) if artifact else None
    if not chat or chat.status != "succeeded" or not may_replace(db, chat.project_id):
        raise ArtifactDeliveryError("源附件或工作区文件权限已变化。")
    item = db.scalar(select(ProjectFile).where(ProjectFile.id == target_id, ProjectFile.user_id == user_id,
        ProjectFile.project_id == chat.project_id).with_for_update().execution_options(populate_existing=True))
    if (not item or Path(item.file_name).suffix.lower() not in {".txt", ".md"}
            or WorkspaceFileToolProvider.is_sensitive_file_name(item.file_name) or item.parsed_text is None):
        raise ArtifactDeliveryError("请选择同一工作区内可读取的非敏感 TXT 或 Markdown 文件。")
    try:
        if not target_bytes_match(db, item):
            raise ArtifactDeliveryError("目标原件与预览正文不一致或不可下载。")
        payload, _, data = artifact_payload(artifact)
        if chat.schedule_id:
            from app.services.schedule_delivery import require_schedule_delivery
            require_schedule_delivery(db, chat, payload, target_id)
        if payload["format"] not in {"text", "markdown"} or not data.decode().strip():
            raise ValueError()
    except ArtifactDeliveryError:
        raise
    except (ValueError, OSError, TypeError, KeyError) as exc:
        raise ArtifactDeliveryError("需要可校验的非空纯文本或 Markdown 附件。") from exc
    source = {"artifact_id": artifact.id, "content_hash": artifact.content_hash, "chat_run_id": chat.id,
              "target_name": item.file_name}
    return chat, item, source, data


def prepare_replace(db, user_id, artifact_id, target_id, expected_revision_id=None, *, commit=True):
    from app.services.agent_runtime_service import AgentRuntimeService

    chat, item, source, data = _replacement(db, user_id, artifact_id, target_id)
    if expected_revision_id is None:
        baseline = ensure_current_revision(db=db, project_file=item)
        result = {"file_id": item.id, "file_name": item.file_name, "revision_id": baseline.id}
        db.commit()
        return result
    if data.decode() == item.parsed_text:
        raise ArtifactDeliveryError("目标文件正文已相同，无需重复写入。")
    return AgentRuntimeService(db).propose_file_edit(user_id=user_id, project_id=chat.project_id,
        call_id=artifact_id, file_id=target_id, old_string="", new_string=data.decode(), replace_entire_content=True,
        expected_revision_id=expected_revision_id, conversation_id=chat.conversation_id,
        assistant_message_id=chat.assistant_message_id, artifact_source=source, commit=commit)


def publish_text(db, item, data):
    item.storage_key = publish_private_file(db, settings.upload_dir, (item.user_id, "project_documents", item.project_id),
                                           item.file_name, data)
    item.file_size = len(data)
    item.mime_type = "text/markdown" if item.file_name.lower().endswith(".md") else "text/plain"


def publish_replace(db, run, approval, draft, source):
    from app.services.agent_runtime_service import AgentRuntimeError

    try:
        chat, item, current, data = _replacement(db, run.user_id, approval.target_id, draft.project_file_id)
        if (current != source or approval.decision_mode == "full_workspace_policy" or draft.old_string
                or draft.restore_revision_id or draft.expected_revision_id != draft.base_revision_id
                or (chat.project_id, chat.conversation_id, chat.assistant_message_id) !=
                   (run.project_id, run.conversation_id, run.assistant_message_id) or data != draft.new_string.encode()):
            raise ValueError()
        publish_text(db, item, data)
    except (ValueError, OSError, TypeError, KeyError) as exc:
        raise AgentRuntimeError("artifact_changed", "附件、目标或权限已变化，无法写回。") from exc
