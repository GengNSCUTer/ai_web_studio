"""工作区保存产物时使用现有审批协议，复用聊天运行身份和文件交付。"""

import base64
from datetime import timedelta
import hashlib
import hmac
import json
from uuid import uuid4

from sqlalchemy import select

from app.core.config import settings
from app.models.agent_runtime import AgentApproval, AgentRun, AgentRunAuditEvent
from app.models.chat_run import ChatRun
from app.models.conversation import Conversation
from app.models.project import Project
from app.models.tool_config import WorkspaceAgentPolicy
from app.services.agent_artifact_store import AgentArtifactStore
from app.services.artifact_rendering import MIME_TYPES
from app.services.runtime_lease import aware, utcnow
from app.services.workspace_artifact_delivery import read_private_export, store_workspace_artifact


SAVE_ACTION = "agent.artifacts.save_to_workspace"


class ArtifactDeliveryError(ValueError):
    pass


def private_artifact(db, user_id, artifact_id):
    store = AgentArtifactStore(db)
    item = store.get(user_id, artifact_id)
    run = store.owner(item) if item else None
    if (not isinstance(run, ChatRun) or run.user_id != user_id or run.project_id != item.project_id
            or item.artifact_type != "rendered_file" or item.prompt_state != "stored"):
        return None
    conversation = db.get(Conversation, run.conversation_id, populate_existing=True)
    project = db.get(Project, run.project_id, populate_existing=True) if run.project_id else None
    if (not conversation or (conversation.user_id, conversation.project_id) != (user_id, run.project_id)
            or run.project_id and (not project or project.user_id != user_id)):
        return None
    try:
        # 派生附件不得脱离上游来源的可见性、版本与时效。
        if json.loads(item.content_json).get("sources") and not store.reusable(run, item):
            return None
    except (ValueError, KeyError, AttributeError, TypeError):
        return None
    return item


def artifact_payload(artifact, *, upload_dir=None):
    AgentArtifactStore.verify_content(artifact)
    payload = json.loads(artifact.content_json)
    if "storage_key" in payload:
        data = read_private_export(upload_dir or settings.upload_dir, artifact.user_id, artifact.chat_run_id, payload["storage_key"])
        if hashlib.sha256(data).hexdigest() != payload["file_digest"]:
            raise ArtifactDeliveryError("私有文件已变化。")
    else:
        data = base64.b64decode(payload["data_base64"], validate=True)
    return payload, MIME_TYPES[payload["format"]], data


class ArtifactDeliveryService:
    def __init__(self, db):
        self.db = db

    def _lock_run(self, run_id, user_id):
        run = self.db.scalar(select(AgentRun).where(AgentRun.id == run_id, AgentRun.user_id == user_id)
            .with_for_update().execution_options(populate_existing=True))
        chat = self.db.get(ChatRun, run.chat_run_id, populate_existing=True) if run and run.chat_run_id else None
        if (not run or not run.project_id or not chat or chat.status != "succeeded"
                or (chat.user_id, chat.project_id) != (user_id, run.project_id)):
            raise ArtifactDeliveryError("请选择工作区会话中已完成的文件产物。")
        return run

    def _verify_workspace(self, project_id):
        policy = self.db.get(WorkspaceAgentPolicy, project_id, populate_existing=True)
        if policy and policy.permission_mode == "read_only":
            raise ArtifactDeliveryError("当前工作区只读，文件仍可下载。")

    def prepare(self, user_id, artifact_id):
        artifact = private_artifact(self.db, user_id, artifact_id)
        if not artifact:
            raise ArtifactDeliveryError("产物不存在或无权访问。")
        # 同一父行串行创建保存审批，避免并发点击重复建立业务动作。
        chat = self.db.get(ChatRun, artifact.chat_run_id, with_for_update=True, populate_existing=True)
        if not chat or chat.status != "succeeded" or chat.user_id != user_id or not chat.project_id:
            raise ArtifactDeliveryError("请选择工作区会话中已完成的文件产物。")
        if chat.schedule_id:
            raise ArtifactDeliveryError("计划附件仅允许按原计划交付，不能另存为工作区文件。")
        self._verify_workspace(chat.project_id)
        try:
            artifact_payload(artifact)
        except (ValueError, TypeError, KeyError, OSError) as exc:
            raise ArtifactDeliveryError("文件产物无法校验。") from exc
        run = self.db.scalar(select(AgentRun).where(AgentRun.chat_run_id == chat.id).with_for_update())
        if run is None:
            run = AgentRun(user_id=chat.user_id, project_id=chat.project_id, chat_run_id=chat.id,
                conversation_id=chat.conversation_id, assistant_message_id=chat.assistant_message_id,
                runtime_kind="chat_artifact_approval", status="succeeded", finished_at=utcnow(),
                idempotency_key=f"chat-artifact-approval:{chat.id}")
            self.db.add(run)
            self.db.flush()
        elif (run.user_id, run.project_id) != (chat.user_id, chat.project_id):
            raise ArtifactDeliveryError("当前会话的工作区范围已变化。")
        approval = self.db.scalar(select(AgentApproval).where(AgentApproval.run_id == run.id,
            AgentApproval.target_id == artifact.id, AgentApproval.user_id == user_id,
            AgentApproval.action == SAVE_ACTION).with_for_update().execution_options(populate_existing=True))
        if approval is None:
            approval_id = str(uuid4())
            approval = AgentApproval(id=approval_id, run_id=run.id, step_id=approval_id,
                user_id=user_id, action=SAVE_ACTION, target_id=artifact.id,
                arguments_hash=artifact.content_hash, status="pending", expires_at=utcnow() + timedelta(hours=24))
            self.db.add(approval)
        elif approval.status != "consumed" and (approval.status != "pending" or aware(approval.expires_at) <= utcnow()):
            approval.status, approval.nonce_hash = "pending", None
            approval.expires_at = utcnow() + timedelta(hours=24)
            self._audit(run, approval, "artifact_save_reopened")
        self.db.flush()
        response = self._result(run, approval)
        self.db.commit()
        return response

    def decide(self, user_id, approval_id, *, token=None, expected_state_version=None):
        where = (AgentApproval.id == approval_id, AgentApproval.user_id == user_id, AgentApproval.action == SAVE_ACTION)
        run_id = self.db.scalar(select(AgentApproval.run_id).where(*where))
        run = self._lock_run(run_id, user_id)
        approval = self.db.scalar(select(AgentApproval).where(*where).with_for_update().execution_options(populate_existing=True))
        if not approval or approval.run_id != run.id or not approval.target_id:
            raise ArtifactDeliveryError("保存审批不存在。")
        if approval.status == ("consumed" if token is not None else "rejected"):
            response = self._result(run, approval)
            self.db.commit()
            return response
        if expected_state_version is not None and expected_state_version != run.state_version:
            raise ArtifactDeliveryError("审批版本已变化，请重新确认。")
        if approval.status not in {"pending", "expired"}:
            raise ArtifactDeliveryError("当前保存请求已结束。")
        if token is not None:
            self._approve(run, approval, token)
        else:
            approval.status = "rejected"
        approval.nonce_hash = None
        self._audit(run, approval, "artifact_save_applied" if token is not None else "artifact_save_rejected")
        response = self._result(run, approval)
        self.db.commit()
        return response

    def _approve(self, run, approval, token):
        if (approval.status != "pending" or aware(approval.expires_at) <= utcnow() or not approval.nonce_hash
                or not hmac.compare_digest(approval.nonce_hash, hashlib.sha256(token.encode()).hexdigest())):
            raise ArtifactDeliveryError("确认挑战已过期或不匹配。")
        self._verify_workspace(run.project_id)
        artifact = private_artifact(self.db, run.user_id, approval.target_id)
        if (not artifact or artifact.chat_run_id != run.chat_run_id or artifact.content_hash != approval.arguments_hash):
            raise ArtifactDeliveryError("已确认的文件版本发生变化。")
        try:
            payload, mime, data = artifact_payload(artifact)
            item = store_workspace_artifact(self.db, upload_dir=settings.upload_dir,
                delivery_id=f"aiws-artifact-delivery:{approval.step_id}", project_id=run.project_id, user_id=run.user_id,
                file_name=payload["file_name"], mime_type=mime,
                text=data.decode() if payload["format"] in {"text", "markdown"} else payload["text"], data=data)
            from app.services.workspace_file_provenance import ensure_current_revision
            revision = ensure_current_revision(db=self.db, project_file=item)
            revision.source_run_id, revision.source_step_id = run.id, approval.step_id
            if payload["format"] in {"text", "markdown"}:
                revision.created_by = "artifact_create"
        except (ValueError, TypeError, KeyError, OSError) as exc:
            raise ArtifactDeliveryError("文件产物无法保存。") from exc
        approval.status, approval.consumed_at = "consumed", utcnow()
        approval.result_json = json.dumps({"file_id": item.id, "file_name": item.file_name, "revision_id": revision.id})

    def _audit(self, run, approval, event):
        run.state_version += 1
        self.db.add(AgentRunAuditEvent(run_id=run.id, step_sequence=run.current_step, state_version=run.state_version,
            details_json=json.dumps([{"type": event, "approval_id": approval.id}])))

    @staticmethod
    def _result(run, approval):
        return {"approval_id": approval.id, "status": approval.status, "state_version": run.state_version,
                **json.loads(approval.result_json or "{}")}
