"""对话与任务详情共用的交付核验。成功写入和当前仍可回读分别取证。"""

import json
from sqlalchemy import select, text

from app.models.agent_runtime import AgentApproval, AgentRun, FileRevision, PatchDraft
from app.models.chat_run import ChatRun
from app.models.conversation import Conversation
from app.models.message import Message
from app.models.project import Project
from app.models.project_file import ProjectFile
from app.services.agent_artifact_store import AgentArtifactStore, artifact_namespace
from app.services.artifact_delivery_service import SAVE_ACTION, artifact_payload, private_artifact
from app.services.artifact_edit import may_replace
from app.services.artifact_projection import authorized_body
from app.services.document_delivery_service import DocumentDeliveryService
from app.services.runtime_lease import aware, utcnow
from app.services.tools.credentials import ToolCredentialResolver
from app.services.workspace_file_provenance import content_hash


KINDS = ("chat_large_read", "rendered_file")
EDIT = "workspace.files.apply_edit"
INVALID = (ValueError, TypeError, KeyError, OSError, AttributeError)


def _conversation(db, uid, cid):
    conversation = db.get(Conversation, cid, populate_existing=True)
    if not conversation or conversation.user_id != uid:
        return None
    if conversation.project_id:
        project = db.get(Project, conversation.project_id, populate_existing=True)
        if not project or project.user_id != uid:
            return None
    return conversation


def _current_chats(uid):
    return select(ChatRun).join(Message, Message.id == ChatRun.assistant_message_id).where(
        ChatRun.user_id == uid, Message.conversation_id == ChatRun.conversation_id,
        Message.generation_id == ChatRun.generation_id, Message.role == "assistant")


def message_ids(db, uid, cid):
    conversation = _conversation(db, uid, cid)
    if not conversation:
        return []
    query = _current_chats(uid).where(ChatRun.conversation_id == cid, ChatRun.project_id == conversation.project_id)
    if db.get_bind().dialect.name == "postgresql":
        return list(db.scalars(query.with_only_columns(ChatRun.assistant_message_id).where(text("""EXISTS (
            SELECT 1 FROM aiws_graph.store s WHERE s.prefix=:prefix AND s.value->>'owner_type'='chat'
            AND s.value->>'owner'=chat_runs.id AND s.value->>'kind' IN ('chat_large_read','rendered_file'))""")),
            {"prefix": ".".join(artifact_namespace(uid, conversation.project_id or "global"))}))
    store = AgentArtifactStore(db)
    return [chat.assistant_message_id for chat in db.scalars(query)
            if any(store.for_run(chat, kind=kind, limit=1) for kind in KINDS)]


def _readback(db, chat, run, approval, item, receipt, data, body):
    revision = db.scalar(select(FileRevision).where(FileRevision.project_file_id == item.id)
        .order_by(FileRevision.revision_number.desc()).limit(1).execution_options(populate_existing=True))
    if (not revision or not data or not approval.consumed_at or receipt.get("file_id") != item.id
            or receipt.get("file_name") != item.file_name or receipt.get("revision_id") != revision.id
            or (revision.source_run_id, revision.source_step_id) != (run.id, approval.step_id)
            or item.parsed_text != body or revision.parsed_text != body or revision.content_hash != content_hash(body)):
        return False
    resolved = DocumentDeliveryService(db).resolve_download_path(user_id=chat.user_id,
        project_id=chat.project_id, file_id=item.id)
    if not resolved or resolved[1].stat().st_size != len(data):
        return False
    with resolved[1].open("rb") as handle:
        return handle.read(len(data) + 1) == data


def _delivery(db, chat, artifact, approval, run, draft, data, body):
    replace = approval.action == EDIT
    status = approval.status
    if draft and draft.status == "conflict":
        status = "conflict"
    elif status == "pending" and aware(approval.expires_at) <= utcnow():
        status = "expired"
    result = {"mode": "replace" if replace else "create", "approval_id": approval.id, "agent_run_id": run.id,
              "status": status if status in {"rejected", "conflict", "pending", "expired"} else "unverified"}
    try:
        receipt = json.loads(approval.result_json or "{}")
        file_id = draft.project_file_id if draft else receipt.get("file_id")
        item = db.get(ProjectFile, file_id, populate_existing=True) if file_id else None
        if item and (item.user_id, item.project_id) == (chat.user_id, chat.project_id):
            result.update(file_id=item.id, file_name=item.file_name, revision_id=receipt.get("revision_id"),
                          base_revision_id=draft.base_revision_id if draft else None)
        else:
            item = None
        if replace:
            source = json.loads(run.input_json).get("artifact_source")
            valid = (draft and item and draft.run_id == run.id and draft.arguments_hash == approval.arguments_hash
                     and source == {"artifact_id": artifact.id, "content_hash": artifact.content_hash,
                                    "chat_run_id": chat.id, "target_name": item.file_name}
                     and draft.new_string == body and draft.status == "applied")
        else:
            valid = run.chat_run_id == chat.id and approval.arguments_hash == artifact.content_hash
        if (valid and item and status == "consumed" and _readback(db, chat, run, approval, item, receipt, data, body)):
            result["status"] = "verified"
    except INVALID:
        pass
    if result["status"] == "unverified":
        result["reason"] = "来源、修订回执或当前下载内容无法核验。"
    return result


def deliveries(db, uid, *, run_id=None, assistant_message_id=None):
    query = select(ChatRun).where(ChatRun.id == run_id, ChatRun.user_id == uid) if run_id else (
        _current_chats(uid).where(ChatRun.assistant_message_id == assistant_message_id))
    chat = db.scalar(query.execution_options(populate_existing=True))
    conversation = _conversation(db, uid, chat.conversation_id) if chat else None
    if not conversation or conversation.project_id != chat.project_id:
        return []
    store = AgentArtifactStore(db)
    writable = bool(chat.project_id and chat.status == "succeeded" and
        ToolCredentialResolver(db).get_workspace_permission_mode(project_id=chat.project_id) != "read_only")
    results = []
    more = False
    for kind in KINDS:
        artifacts = store.for_run(chat, kind=kind, limit=129)
        more |= len(artifacts) > 128
        for artifact in artifacts[:128]:
            row = {"artifact_id": artifact.id, "run_id": chat.id, "project_id": chat.project_id,
                   "status": "available", "can_create": False, "can_replace": False, "deliveries": []}
            if kind == "chat_large_read":
                body = authorized_body(db, chat, artifact)
                if body:
                    results.append(dict(row, kind="analysis", total_chars=len(body)))
                else:
                    results.append(dict(row, kind="analysis", status="unverified", reason="原始来源已失效或当前无法核验。"))
                continue
            row["kind"] = "attachment"
            try:
                source = private_artifact(db, uid, artifact.id)
                if not source or source.chat_run_id != chat.id:
                    raise ValueError()
                payload, _, data = artifact_payload(source)
                plain = payload["format"] in {"text", "markdown"}
                body = data.decode() if plain else payload["text"]
                row.update(file_name=payload["file_name"], total_chars=len(body), can_create=writable,
                           can_replace=writable and plain and may_replace(db, chat.project_id),
                           download_url=f"/api/artifacts/{artifact.id}/download")
                if chat.schedule_id:
                    evidence = payload.get("schedule") or {}
                    row.update(can_create=False, gaps=evidence.get("gaps", []), can_replace=False,
                               report_file_id=evidence.get("target_id"))
                    if evidence.get("target_id") and not row["gaps"] and may_replace(db, chat.project_id):
                        from app.services.schedule_delivery import require_schedule_delivery
                        try:
                            require_schedule_delivery(db, chat, payload, evidence["target_id"], lock=False)
                            row["can_replace"] = True
                        except ValueError:
                            row["reason"] = "原件、来源版本或权限已变化。"
            except INVALID:
                data = body = None
                row.update(status="unverified", reason="私有附件已失效或字节校验失败。")
            approvals = db.execute(select(AgentApproval, AgentRun, PatchDraft)
                .join(AgentRun, AgentRun.id == AgentApproval.run_id)
                .outerjoin(PatchDraft, PatchDraft.step_id == AgentApproval.step_id)
                .where(AgentApproval.user_id == uid, AgentApproval.target_id == artifact.id,
                       AgentApproval.action.in_((SAVE_ACTION, EDIT)), AgentRun.user_id == uid,
                       AgentRun.project_id == chat.project_id, AgentRun.conversation_id == chat.conversation_id,
                       AgentRun.assistant_message_id == chat.assistant_message_id)
                .order_by(AgentApproval.created_at.desc(), AgentApproval.id.desc()).execution_options(populate_existing=True))
            row["deliveries"] = [_delivery(db, chat, artifact, *entry, data, body) for entry in approvals]
            results.append(row)
    if more and results:
        results[0]["more_results"] = True
    return results
