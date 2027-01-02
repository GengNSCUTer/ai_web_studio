from __future__ import annotations

import difflib
import hmac
import json
import secrets
from uuid import uuid4
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models.agent_runtime import (
    AgentApproval,
    AgentRunAuditEvent,
    AgentRun,
    FileRevision,
    PatchDraft,
)
from app.models.chat_run import ChatRun
from app.models.conversation import Conversation
from app.models.message import Message
from app.models.project_file import ProjectFile
from app.services.chat_agent_wait import wake_chat_agent
from app.services.tools.providers.workspace_files import WorkspaceFileToolProvider
from app.services.workspace_file_provenance import (content_hash, ensure_current_revision, is_versioned_binary,
    record_file_revision, retain_binary_revision, verify_binary_revision)
from app.services.tools.catalog import ToolCatalog
from app.services.tools.credentials import ToolCredentialResolver
from app.services.tools.schemas import tool_execution_snapshot


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


# 现有提案继续按相同业务版本校验。
FILE_APPROVAL_VERSION = "langgraph_approval_v1"


class AgentRuntimeError(RuntimeError):
    def __init__(self, code: str, message: str) -> None:
        self.code = code
        super().__init__(message)


@dataclass(frozen=True)
class FileEditProposal:
    run_id: str
    step_id: str
    patch_draft_id: str
    approval_id: str
    file_id: str
    file_name: str
    diff_text: str
    arguments_hash: str
    expires_at: datetime
    renewed: bool = False


@dataclass(frozen=True)
class FileEditApplyResult:
    run_id: str
    step_id: str
    patch_draft_id: str
    approval_id: str
    file_id: str
    revision_id: str | None
    revision_number: int | None
    status: str


class AgentRuntimeService:
    MAX_DIFF_CHARS = 20_000

    def __init__(self, db: Session) -> None:
        self.db = db

    def _finish_edit(self, commit):
        if commit:
            self.db.commit()
        else:
            self.db.flush()

    @staticmethod
    def _hash_text(value: str) -> str:
        return content_hash(value)

    @classmethod
    def _arguments_hash(
        cls,
        *,
        user_id: str,
        project_id: str,
        file_id: str,
        old_string: str,
        new_string: str,
        expected_revision_id: str | None,
        binary_restore=None, artifact_source=None,
    ) -> str:
        arguments = {"user_id": user_id, "project_id": project_id, "tool_key": "workspace.files.apply_edit",
            "file_id": file_id, "old_string": old_string, "new_string": new_string,
            "expected_revision_id": expected_revision_id}
        if artifact_source is not None:
            arguments["artifact_source"] = artifact_source
        if binary_restore is not None:
            arguments["binary_restore"] = binary_restore
        payload = json.dumps(arguments, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        return cls._hash_text(payload)

    def _new_edit_request(self, existing, step, user_id, project_id, conversation_id, assistant_id):
        """锁定当前聊天步骤后，核对同用户、同项目中新用户消息的归属和先后。"""
        from app.services.tools.action_guard import FileActions

        if (not step or not assistant_id or not existing.assistant_message_id or not conversation_id
                or (existing.user_id, existing.project_id) != (user_id, project_id)):
            return False
        chat = self.db.get(ChatRun, step.chat_run_id)
        if (not chat or (chat.user_id, chat.project_id, chat.conversation_id, chat.assistant_message_id)
                != (user_id, project_id, conversation_id, assistant_id)
                or chat.source != "chat" or chat.execution_mode != "interactive"):
            return False
        request = json.loads(chat.request_json)
        payload = request["payload"]
        if request.get("kind") != "new" or payload.get("tool_run_mode") != "auto":
            return False
        old = self.db.get(Message, existing.assistant_message_id)
        user = self.db.get(Message, chat.user_message_id)
        current = self.db.get(Message, assistant_id)
        if (not old or not user or not current or old.role != "assistant" or old.conversation_id != existing.conversation_id
                or user.role != "user" or current.role != "assistant" or user.content != payload.get("content")
                or current.generation_id != chat.generation_id or user.conversation_id != conversation_id
                or current.conversation_id != conversation_id or current.sequence is None
                or user.sequence != current.sequence - 1 or not FileActions.for_request(user.content).workspace_edit):
            return False
        prior_generation = json.loads(existing.planner_state_json).get("chat_generation")
        if prior_generation and old.generation_id != prior_generation:
            return False
        if existing.conversation_id == conversation_id:
            return old.sequence is not None and old.sequence < user.sequence
        # 不同对话序号不可比。只有原对话仍属本人且时间严格更早，才可独立申请。
        return bool(old.created_at < user.created_at and self.db.scalar(select(Conversation.id).where(
            Conversation.id == old.conversation_id, Conversation.user_id == user_id, Conversation.project_id == project_id)))

    def propose_file_edit(
        self,
        *,
        user_id: str,
        project_id: str | None,
        call_id: str,
        file_id: str,
        old_string: str,
        new_string: str,
        depends_on: list[str] | None = None,
        conversation_id: str | None = None,
        assistant_message_id: str | None = None,
        replace_entire_content: bool = False,
        expected_revision_id: str | None = None,
        expected_content_hash: str | None = None,
        restore_revision_id: str | None = None,
        artifact_source: dict | None = None,
        commit: bool = True,
    ) -> FileEditProposal:
        if not project_id:
            raise AgentRuntimeError("project_required", "文件写入必须关联当前工作区。")
        if not file_id or (not old_string and not replace_entire_content):
            raise AgentRuntimeError("invalid_arguments", "file_id 和非空 old_string 为必填项。")
        from app.services.tools.business_receipt import link_business_receipt, lock_business_receipt
        invocation_step = lock_business_receipt(self.db, "workspace.files.apply_edit")
        project_file = self.db.scalars(
            select(ProjectFile)
            .where(
                ProjectFile.id == file_id,
                ProjectFile.user_id == user_id,
                ProjectFile.project_id == project_id,
            )
            .execution_options(populate_existing=True)
            .with_for_update()
            .limit(1)
        ).first()
        if not project_file:
            raise AgentRuntimeError("file_not_found", "工作区中未找到该文件。")
        # 写入不经过只读Provider，在创建Diff和审批前再次拦截敏感文件。
        if WorkspaceFileToolProvider.is_sensitive_file_name(project_file.file_name):
            raise AgentRuntimeError(
                "sensitive_file_blocked",
                "出于安全原因，该敏感文件不允许通过 Agent 工具修改。",
            )
        self._validate_context_scope(
            user_id=user_id,
            project_id=project_id,
            conversation_id=conversation_id,
            assistant_message_id=assistant_message_id,
        )

        if expected_content_hash is not None:
            from app.services.workspace_file_provenance import content_hash
            if expected_content_hash != content_hash(project_file.parsed_text or ""):
                raise AgentRuntimeError("file_revision_conflict", "文件内容已变化，请重新读取并生成 Diff。")
        base_revision = self._ensure_current_revision(project_file)
        if expected_revision_id and expected_revision_id != base_revision.id:
            raise AgentRuntimeError("file_revision_conflict", "文件版本已变化，请重新读取并生成 Diff。")
        original = project_file.parsed_text or ""
        restore, binary_restore = None, None
        if restore_revision_id:
            restore, binary_restore = self._binary_restore(project_file, base_revision, restore_revision_id)
            if base_revision.binary_digest == restore.binary_digest:
                raise AgentRuntimeError("already_current_revision", "该历史版本已经是文件当前原件。")
        if replace_entire_content:
            updated = new_string
        else:
            matches = original.count(old_string)
            if matches == 0:
                raise AgentRuntimeError("stale_edit", "old_string 未在当前版本中找到，请重新读取文件。")
            if matches > 1:
                raise AgentRuntimeError("ambiguous_edit", f"old_string 出现 {matches} 次，请提供更多上下文。")
            updated = original.replace(old_string, new_string, 1)
        arguments_hash = self._arguments_hash(
            user_id=user_id,
            project_id=project_id,
            file_id=file_id,
            old_string=old_string,
            new_string=new_string,
            expected_revision_id=expected_revision_id, binary_restore=binary_restore, artifact_source=artifact_source,
        )
        # call_id 由 Planner 生成，跨请求重试时可能变化，不能作为幂等主键。
        # 参数哈希 + 当前基线内容哈希把“同一版本上的同一修改”稳定绑定在一起；
        # 文件版本变化后则允许生成新的冲突修复提案。
        idempotency_key = f"file-edit:{user_id}:{arguments_hash}:{self._hash_text(original)}"
        existing_run = self.db.scalars(
            select(AgentRun).where(AgentRun.idempotency_key == idempotency_key).limit(1)
        ).first()
        renewed = False
        if existing_run and (artifact_source or existing_run.assistant_message_id != assistant_message_id):
            previous = self.db.scalar(select(AgentApproval).where(AgentApproval.run_id == existing_run.id))
            closed = previous and (previous.status in {"rejected", "expired"} or
                (previous.status == "pending" and self._as_utc(previous.expires_at) <= utcnow()))
            if not artifact_source:
                # 跨轮不能沿用其他消息的待批提案或把之前的拒绝当作授权。
                if not (closed and expected_revision_id and expected_content_hash and self._new_edit_request(
                        existing_run, invocation_step, user_id, project_id, conversation_id, assistant_message_id)):
                    raise AgentRuntimeError("approval_scope_changed", "无法复用审批，请核实当前版本和操作状态。")
                renewed = True
            if closed:
                # 保留原审批及拒绝记录，让当前请求独立产生一次新的人工确认。
                existing_run.idempotency_key = f"closed-file-edit:{existing_run.id}"
                self.db.flush()
                existing_run = None
        if existing_run:
            generation = json.loads(existing_run.planner_state_json).get("chat_generation")
            if generation and self.db.scalar(select(Message.generation_id).where(
                    Message.id == assistant_message_id)) != generation:
                raise AgentRuntimeError("approval_scope_changed", "原消息已重新生成，不能沿用旧审批。")
            proposal = self._proposal_for_run(existing_run, user_id)
            if invocation_step is not None:
                link_business_receipt(invocation_step, "file_edit", proposal.approval_id)
                self._finish_edit(commit)
            return proposal

        diff_text = "\n".join(
            difflib.unified_diff(
                original.splitlines(),
                updated.splitlines(),
                fromfile=f"a/{project_file.file_name}",
                tofile=f"b/{project_file.file_name}",
                lineterm="",
                n=3,
            )
        )
        if restore:
            diff_text = (f"恢复二进制文件到 v{restore.revision_number}\n"
                         f"原件 SHA-256 {base_revision.binary_digest}\n历史原件 SHA-256 {restore.binary_digest}\n\n{diff_text}")
        if len(diff_text) > self.MAX_DIFF_CHARS:
            diff_text = diff_text[: self.MAX_DIFF_CHARS].rstrip() + "\n[Diff 已截断；应用时仍校验完整内容哈希]"
        expires_at = utcnow() + timedelta(minutes=30)
        run = AgentRun(
            user_id=user_id,
            project_id=project_id,
            conversation_id=conversation_id,
            assistant_message_id=assistant_message_id,
            status="waiting_approval",
            input_json=json.dumps({"file_id": file_id, "tool_key": "workspace.files.apply_edit",
                                   **({"artifact_source": artifact_source} if artifact_source else {})}),
            planner_state_json=json.dumps({"call_id": call_id, "depends_on": depends_on or [],
                "runtime_engine": FILE_APPROVAL_VERSION,
                **({"renewed": True} if renewed else {}),
                **({"chat_generation": self.db.get(Message, assistant_message_id).generation_id}
                   if invocation_step and assistant_message_id else {}),
                "tool_snapshot": tool_execution_snapshot(ToolCatalog().get("workspace.files.apply_edit"))}),
            idempotency_key=idempotency_key,
            state_version=1,
            current_step=1,
        )
        self.db.add(run)
        self.db.flush()
        draft_id = str(uuid4())
        draft = PatchDraft(
            id=draft_id,
            run_id=run.id,
            step_id=draft_id,
            expected_revision_id=expected_revision_id,
            project_file_id=file_id,
            base_revision_id=base_revision.id,
            restore_revision_id=restore_revision_id,
            base_content_hash=base_revision.content_hash,
            old_string=old_string,
            new_string=new_string,
            proposed_content_hash=self._hash_text(updated),
            diff_text=diff_text,
            arguments_hash=arguments_hash,
            status="proposed",
            expires_at=expires_at,
        )
        approval = AgentApproval(
            run_id=run.id,
            step_id=draft_id,
            user_id=user_id,
            action="workspace.files.apply_edit",
            target_id=artifact_source["artifact_id"] if artifact_source else None,
            arguments_hash=arguments_hash,
            status="pending",
            expires_at=expires_at,
        )
        self.db.add_all([draft, approval])
        self.db.flush()
        link_business_receipt(invocation_step, "file_edit", approval.id)
        self.db.add(
            AgentRunAuditEvent(
                run_id=run.id,
                step_sequence=1,
                state_version=run.state_version,
                details_json=json.dumps(
                    [{"type": "approval_required", "approval_id": approval.id, "patch_draft_id": draft.id}]
                ),
            )
        )
        try:
            self._finish_edit(commit)
        except IntegrityError:
            if not commit:
                raise
            self.db.rollback()
            existing_run = self.db.scalars(
                select(AgentRun).where(AgentRun.idempotency_key == idempotency_key).limit(1)
            ).first()
            if not existing_run or existing_run.assistant_message_id != assistant_message_id:
                raise
            proposal = self._proposal_for_run(existing_run, user_id)
            if invocation_step is not None:
                invocation_step = lock_business_receipt(self.db, "workspace.files.apply_edit")
                link_business_receipt(invocation_step, "file_edit", proposal.approval_id)
                self._finish_edit(commit)
            return proposal
        proposal = FileEditProposal(
            run_id=run.id,
            step_id=draft_id,
            patch_draft_id=draft.id,
            approval_id=approval.id,
            file_id=file_id,
            file_name=project_file.file_name,
            diff_text=diff_text,
            arguments_hash=arguments_hash,
            expires_at=expires_at,
            renewed=renewed,
        )
        return proposal

    @staticmethod
    def _validate_file_approval_run(approval, run, draft, expected_state_version):
        if (approval.action != "workspace.files.apply_edit" or run.user_id != approval.user_id
                or draft.run_id != run.id or draft.step_id != approval.step_id):
            raise AgentRuntimeError("approval_not_found", "审批不存在。")
        state = json.loads(run.planner_state_json or "{}")
        if run.runtime_kind != "file_edit" or state.get("runtime_engine") != FILE_APPROVAL_VERSION:
            raise AgentRuntimeError("unsupported_runtime_version", "未知或缺失文件审批运行时，请重新生成提案。")
        if expected_state_version is not None and run.state_version != expected_state_version:
            raise AgentRuntimeError("approval_version_conflict", "审批版本已变化，请重新查看提案。")
        if run.status != "waiting_approval" or draft.status not in {"proposed", "expired"}:
            raise AgentRuntimeError("approval_not_pending", "当前任务不再等待文件审批。")
        return state

    def issue_approval_challenge(self, *, approval_id: str, user_id: str) -> str:
        approval = self.db.scalars(
            select(AgentApproval)
            .where(AgentApproval.id == approval_id, AgentApproval.user_id == user_id)
            .with_for_update()
        ).first()
        if not approval:
            raise AgentRuntimeError("approval_not_found", "审批不存在。")
        if approval.status == "consumed":
            raise AgentRuntimeError("already_consumed", "该审批已完成，无需重复获取确认挑战。")
        if approval.status != "pending":
            raise AgentRuntimeError("approval_not_pending", "当前审批无法取得确认挑战。")
        if self._as_utc(approval.expires_at) <= utcnow():
            approval.status, approval.nonce_hash = "expired", None
            self.db.commit()
            raise AgentRuntimeError("approval_expired", "审批已失效，请重新生成编辑提案。")
        token = secrets.token_urlsafe(32)
        approval.nonce_hash = self._hash_text(token)
        self.db.commit()
        return token

    def apply_trusted_workspace_file_edit(
        self,
        *,
        proposal: FileEditProposal,
        user_id: str,
    ) -> FileEditApplyResult:
        """按当前工作区明确策略应用受控修改，仍保留CAS与审计，不是通用审批旁路。"""

        approval = self.db.scalars(
            select(AgentApproval)
            .where(AgentApproval.id == proposal.approval_id, AgentApproval.user_id == user_id)
            .with_for_update()
        ).first()
        if not approval:
            raise AgentRuntimeError("approval_not_found", "审批不存在。")
        if approval.target_id:
            raise AgentRuntimeError("approval_required", "附件写回需要用户明确确认。")
        run = self.db.get(AgentRun, approval.run_id)
        if not run or json.loads(run.planner_state_json).get("renewed"):
            raise AgentRuntimeError("approval_required", "重新申请的修改需要用户再次确认。")
        if approval.status == "consumed":
            return self.apply_approved_file_edit(
                approval_id=proposal.approval_id,
                user_id=user_id,
                approval_token="",
            )
        if approval.status != "pending":
            raise AgentRuntimeError("approval_not_pending", "编辑提案当前不可自动应用。")
        approval.decision_mode = "full_workspace_policy"
        token = secrets.token_urlsafe(32)
        approval.nonce_hash = self._hash_text(token)
        self.db.commit()
        return self.apply_approved_file_edit(
            approval_id=proposal.approval_id,
            user_id=user_id,
            approval_token=token,
        )

    def apply_approved_file_edit(
        self,
        *,
        approval_id: str,
        user_id: str,
        approval_token: str,
        expected_state_version: int | None = None,
        commit: bool = True,
    ) -> FileEditApplyResult:
        """在一个事务内校验挑战、权限和文件版本，并提交修订和审批结果。"""
        if commit:
            self.db.expire_all()
        approval = self.db.scalars(
            select(AgentApproval)
            .where(AgentApproval.id == approval_id, AgentApproval.user_id == user_id)
            .with_for_update()
        ).first()
        if not approval or approval.action != "workspace.files.apply_edit":
            raise AgentRuntimeError("approval_not_found", "审批不存在。")
        draft = self.db.scalars(select(PatchDraft).where(PatchDraft.step_id == approval.step_id)).first()
        if not draft:
            raise AgentRuntimeError("draft_missing", "编辑提案不存在。")
        if approval.status == "consumed" and draft.status == "applied":
            revision = self.db.scalars(
                select(FileRevision)
                .where(
                    FileRevision.source_step_id == approval.step_id,
                    FileRevision.project_file_id == draft.project_file_id,
                )
                .limit(1)
            ).first()
            self._finish_edit(commit)
            return self._apply_result(approval, draft, revision, status="applied")
        if approval.status != "pending":
            raise AgentRuntimeError("approval_not_pending", "当前任务不再等待文件审批。")
        if self._as_utc(approval.expires_at) <= utcnow():
            approval.status, approval.nonce_hash = "expired", None
            draft.status = "expired"
            self._finish_edit(commit)
            raise AgentRuntimeError("approval_expired", "审批已失效，请重新生成编辑提案。")
        token_hash = self._hash_text(approval_token or "")
        if not approval.nonce_hash or not hmac.compare_digest(token_hash, approval.nonce_hash):
            raise AgentRuntimeError("invalid_approval_token", "确认挑战不匹配，请重新获取。")

        run = self.db.scalars(select(AgentRun).where(AgentRun.id == approval.run_id).with_for_update()).first()
        project_file = self.db.scalars(
            select(ProjectFile)
            .where(ProjectFile.id == draft.project_file_id, ProjectFile.user_id == user_id)
            .with_for_update()
        ).first()
        if not run or not project_file:
            raise AgentRuntimeError("runtime_state_missing", "Agent 恢复状态不完整，拒绝写入。")
        state = self._validate_file_approval_run(approval, run, draft, expected_state_version)
        resolver = ToolCredentialResolver(self.db)
        mode = resolver.get_workspace_permission_mode(project_id=run.project_id)
        if (mode == "read_only" or not resolver.is_tool_enabled_for_workspace(
                project_id=run.project_id, tool_key="workspace.files.apply_edit")
                or (approval.decision_mode == "full_workspace_policy" and mode != "full_workspace")):
            raise AgentRuntimeError("permission_changed", "当前工作区权限已变化，拒绝应用旧提案。")
        if state.get("tool_snapshot") != tool_execution_snapshot(ToolCatalog().get("workspace.files.apply_edit")):
            raise AgentRuntimeError("tool_snapshot_mismatch", "工具定义已变化，请重新生成提案。")
        self._validate_context_scope(user_id=user_id, project_id=run.project_id,
            conversation_id=run.conversation_id, assistant_message_id=run.assistant_message_id)
        if state.get("chat_generation") and self.db.scalar(select(Message.generation_id).where(
                Message.id == run.assistant_message_id)) != state["chat_generation"]:
            raise AgentRuntimeError("approval_scope_changed", "原消息已重新生成，请重新核对修改请求。")
        if project_file.project_id != run.project_id or WorkspaceFileToolProvider.is_sensitive_file_name(project_file.file_name):
            raise AgentRuntimeError("file_scope_changed", "文件范围或敏感级别已变化，拒绝应用提案。")
        if approval.arguments_hash != draft.arguments_hash:
            raise AgentRuntimeError("arguments_changed", "审批参数哈希不一致，拒绝写入。")
        current = project_file.parsed_text or ""
        latest_revision = self.db.scalar(select(FileRevision.id).where(FileRevision.project_file_id == project_file.id)
            .order_by(FileRevision.revision_number.desc()).limit(1))
        if self._hash_text(current) != draft.base_content_hash or latest_revision != draft.base_revision_id:
            run.status = "conflict"
            draft.status = "conflict"
            approval.status = "expired"
            run.state_version += 1
            self._record_audit(run, None, [{"type": "file_revision_conflict", "draft_id": draft.id}])
            wake_chat_agent(self.db, approval.user_id, "approval", approval.id)
            self._finish_edit(commit)
            raise AgentRuntimeError("file_revision_conflict", "文件已变化，请重新读取并生成 Diff。")
        restore, binary_restore = None, None
        if draft.restore_revision_id:
            restore, binary_restore = self._binary_restore(project_file, self.db.get(FileRevision, latest_revision),
                                                           draft.restore_revision_id)
        source = json.loads(run.input_json or "{}").get("artifact_source")
        if self._arguments_hash(user_id=user_id, project_id=run.project_id, file_id=draft.project_file_id,
                old_string=draft.old_string, new_string=draft.new_string,
                expected_revision_id=draft.expected_revision_id, binary_restore=binary_restore,
                artifact_source=source) != approval.arguments_hash:
            raise AgentRuntimeError("arguments_changed", "提案原始参数已变化，拒绝写入。")
        if restore:
            updated = restore.parsed_text
        elif draft.old_string:
            if current.count(draft.old_string) != 1:
                raise AgentRuntimeError("edit_no_longer_unique", "old_string 已不再唯一，拒绝写入。")
            updated = current.replace(draft.old_string, draft.new_string, 1)
        else:
            # 历史版本恢复和已校验的附件写回可创建完整替换提案；
            # base_content_hash 与 proposed_content_hash 仍提供双重 CAS 校验。
            updated = draft.new_string
        if self._hash_text(updated) != draft.proposed_content_hash:
            raise AgentRuntimeError("proposed_hash_mismatch", "提案内容哈希不一致，拒绝写入。")

        managed_text = self.db.get(FileRevision, latest_revision).created_by in {
            "artifact_create", "artifact_replace", "artifact_text_edit"}
        if source or approval.target_id:
            from app.services.artifact_edit import publish_replace
            publish_replace(self.db, run, approval, draft, source)
        elif managed_text and not restore:
            from app.services.artifact_edit import publish_text, target_bytes_match
            try:
                if not target_bytes_match(self.db, project_file):
                    raise ValueError()
                publish_text(self.db, project_file, updated.encode())
            except (OSError, ValueError) as exc:
                raise AgentRuntimeError("file_revision_conflict", "目标原件已变化或无法保存。") from exc
        if restore:
            project_file.storage_key, project_file.file_size = restore.binary_storage_key, restore.binary_size
        revision = record_file_revision(self.db, project_file, updated,
            created_by=("binary_revision_restore" if restore else "artifact_replace" if source else
                        "artifact_text_edit" if managed_text else "agent_trusted_workspace_edit"
                        if approval.decision_mode == "full_workspace_policy" else "agent_approved_edit"),
            binary_digest=restore.binary_digest if restore else None,
            binary_storage_key=restore.binary_storage_key if restore else None,
            binary_size=restore.binary_size if restore else None, source_run_id=run.id, source_step_id=draft.step_id)
        if source:
            self.db.flush()
            approval.result_json = json.dumps({"file_id": project_file.id, "file_name": project_file.file_name,
                                               "revision_id": revision.id})
        revision_number = revision.revision_number
        draft.status = "applied"
        draft.applied_at = utcnow()
        approval.status = "consumed"
        approval.consumed_at = utcnow()
        approval.nonce_hash = None
        run.status = "succeeded"
        run.finished_at = utcnow()
        run.state_version += 1
        self.db.flush()
        self._record_audit(
            run,
            None,
            [{"type": "file_edit_applied", "revision_id": revision.id, "revision_number": revision_number}],
        )
        wake_chat_agent(self.db, approval.user_id, "approval", approval.id)
        self._finish_edit(commit)
        return self._apply_result(approval, draft, revision, status="applied")

    def reject_approval(self, *, approval_id: str, user_id: str, expected_state_version=None) -> FileEditApplyResult:
        self.db.expire_all()
        approval = self.db.scalars(
            select(AgentApproval)
            .where(AgentApproval.id == approval_id, AgentApproval.user_id == user_id)
            .with_for_update()
        ).first()
        if not approval or approval.action != "workspace.files.apply_edit":
            raise AgentRuntimeError("approval_not_found", "审批不存在。")
        draft = self.db.scalars(select(PatchDraft).where(PatchDraft.step_id == approval.step_id)).first()
        run = self.db.get(AgentRun, approval.run_id, with_for_update=True)
        if approval.status == "consumed":
            raise AgentRuntimeError("already_consumed", "已应用的编辑不能再拒绝。")
        if approval.status == "rejected" and draft:
            return self._apply_result(approval, draft, None, status="rejected")
        if not run or not draft:
            raise AgentRuntimeError("runtime_state_missing", "审批状态不完整。")
        self._validate_file_approval_run(approval, run, draft, expected_state_version)
        if approval.status not in {"pending", "expired"}:
            raise AgentRuntimeError("approval_not_pending", "当前审批不能拒绝。")
        approval.status = "rejected"
        approval.nonce_hash = None
        draft.status = "rejected"
        run.status = "cancelled"
        run.finished_at = utcnow()
        run.state_version += 1
        self._record_audit(run, None, [{"type": "approval_rejected"}])
        wake_chat_agent(self.db, approval.user_id, "approval", approval.id)
        self.db.commit()
        return self._apply_result(approval, draft, None, status="rejected")

    def list_runs(self, *, user_id: str, limit: int = 30) -> list[AgentRun]:
        return list(
            self.db.scalars(
                select(AgentRun)
                .where(AgentRun.user_id == user_id)
                .order_by(AgentRun.created_at.desc())
                .limit(limit)
            ).all()
        )

    def list_file_revisions(self, *, file_id: str, user_id: str, limit: int = 50) -> list[FileRevision]:
        project_file = self.db.scalars(
            select(ProjectFile).where(ProjectFile.id == file_id, ProjectFile.user_id == user_id).limit(1)
        ).first()
        if not project_file:
            raise AgentRuntimeError("file_not_found", "工作区中未找到该文件。")
        return list(
            self.db.scalars(
                select(FileRevision)
                .where(FileRevision.project_file_id == project_file.id)
                .order_by(FileRevision.revision_number.desc())
                .limit(max(1, min(limit, 100)))
            ).all()
        )

    def propose_file_restore(
        self,
        *,
        file_id: str,
        revision_id: str,
        user_id: str,
        conversation_id: str | None = None,
        assistant_message_id: str | None = None,
    ) -> FileEditProposal:
        project_file = self.db.scalars(
            select(ProjectFile).where(ProjectFile.id == file_id, ProjectFile.user_id == user_id).limit(1)
        ).first()
        revision = self.db.scalars(
            select(FileRevision)
            .where(FileRevision.id == revision_id, FileRevision.project_file_id == file_id)
            .limit(1)
        ).first()
        if not project_file or not revision:
            raise AgentRuntimeError("file_not_found", "工作区文件或历史版本不存在。")
        if not project_file.project_id:
            raise AgentRuntimeError("project_required", "恢复历史版本必须关联当前工作区。")
        current = project_file.parsed_text or ""
        binary = is_versioned_binary(project_file.file_name)
        if not binary and self._hash_text(current) == revision.content_hash:
            raise AgentRuntimeError("already_current_revision", "该历史版本已经是文件当前内容。")
        # 恢复是一次完整内容替换，但依然走审批 token、完整内容哈希和基线 CAS。
        return self.propose_file_edit(
            user_id=user_id,
            project_id=project_file.project_id,
            call_id=f"restore:{revision.id}",
            file_id=file_id,
            old_string=current,
            new_string=revision.parsed_text,
            depends_on=[],
            conversation_id=conversation_id,
            assistant_message_id=assistant_message_id,
            replace_entire_content=True,
            restore_revision_id=revision.id if binary else None,
        )

    def _binary_restore(self, file, base, restore_id):
        target = self.db.get(FileRevision, restore_id)
        if not target or not is_versioned_binary(file.file_name):
            raise AgentRuntimeError("file_not_found", "工作区文件或历史版本不存在。")
        try:
            verify_binary_revision(file, target)
            retain_binary_revision(self.db, file, base)
        except (ValueError, OSError) as exc:
            raise AgentRuntimeError("binary_revision_unavailable", str(exc) if isinstance(exc, ValueError)
                                    else "历史版本原件无法读取。") from exc
        return target, {"id": target.id, "base_digest": base.binary_digest, "digest": target.binary_digest}

    def _validate_context_scope(
        self,
        *,
        user_id: str,
        project_id: str,
        conversation_id: str | None,
        assistant_message_id: str | None,
    ) -> None:
        if assistant_message_id and not conversation_id:
            raise AgentRuntimeError("context_scope_mismatch", "关联 Assistant 消息时必须同时提供会话。")
        conversation = (
            self.db.scalars(
                select(Conversation)
                .where(
                    Conversation.id == conversation_id,
                    Conversation.user_id == user_id,
                    Conversation.project_id == project_id,
                )
                .limit(1)
            ).first()
            if conversation_id
            else None
        )
        if conversation_id and not conversation:
            raise AgentRuntimeError("conversation_not_found", "当前工作区中未找到该会话。")
        if assistant_message_id:
            message = self.db.scalars(
                select(Message)
                .where(
                    Message.id == assistant_message_id,
                    Message.conversation_id == conversation_id,
                    Message.role == "assistant",
                )
                .limit(1)
            ).first()
            if not message:
                raise AgentRuntimeError("assistant_message_not_found", "当前会话中未找到 Assistant 消息。")

    def get_run_snapshot(self, *, run_id: str, user_id: str) -> dict[str, Any] | None:
        run = self.db.scalars(
            select(AgentRun).where(AgentRun.id == run_id, AgentRun.user_id == user_id).limit(1)
        ).first()
        if not run:
            return None
        from app.services.agent_artifact_store import AgentArtifactStore
        from app.services.durable_tool_runtime import DurableToolRunService

        steps = DurableToolRunService(self.db).step_views(run)
        store = AgentArtifactStore(self.db)
        artifacts = store.for_run(run)
        if run.chat_run_id:
            chat = self.db.get(ChatRun, run.chat_run_id)
            conversation = self.db.get(Conversation, chat.conversation_id) if chat else None
            if (chat and conversation and (chat.user_id, chat.project_id) == (user_id, run.project_id)
                    and (conversation.user_id, conversation.project_id) == (user_id, run.project_id)):
                artifacts.extend(item for item in store.for_run(chat) if item.artifact_type != "chat_large_read")
        audit_event = self.db.scalars(
            select(AgentRunAuditEvent)
            .where(AgentRunAuditEvent.run_id == run.id)
            .order_by(AgentRunAuditEvent.state_version.desc())
            .limit(1)
        ).first()
        approvals = list(self.db.scalars(select(AgentApproval).where(AgentApproval.run_id == run.id)).all())
        drafts = list(self.db.scalars(select(PatchDraft).where(PatchDraft.run_id == run.id)).all())
        return {"run": run, "steps": steps, "latest_audit_event": audit_event, "approvals": approvals, "drafts": drafts,
                "artifacts": artifacts}

    def _ensure_current_revision(self, project_file: ProjectFile) -> FileRevision:
        return ensure_current_revision(db=self.db, project_file=project_file)

    def _proposal_for_run(self, run: AgentRun, user_id: str) -> FileEditProposal:
        if run.user_id != user_id:
            raise AgentRuntimeError("run_not_found", "Agent Run 不存在。")
        draft = self.db.scalars(select(PatchDraft).where(PatchDraft.run_id == run.id).limit(1)).first()
        approval = self.db.scalars(select(AgentApproval).where(AgentApproval.run_id == run.id).limit(1)).first()
        project_file = self.db.get(ProjectFile, draft.project_file_id) if draft else None
        if not draft or not approval or not project_file:
            raise AgentRuntimeError("runtime_state_missing", "Agent Run 状态不完整。")
        return FileEditProposal(
            run_id=run.id,
            step_id=draft.step_id,
            patch_draft_id=draft.id,
            approval_id=approval.id,
            file_id=draft.project_file_id,
            file_name=project_file.file_name,
            diff_text=draft.diff_text,
            arguments_hash=draft.arguments_hash,
            expires_at=draft.expires_at,
            renewed=bool(json.loads(run.planner_state_json).get("renewed")),
        )

    def _record_audit(self, run: AgentRun, step, observations: list[dict[str, Any]]) -> None:
        self.db.add(
            AgentRunAuditEvent(
                run_id=run.id,
                step_sequence=step.sequence if step else run.current_step,
                state_version=run.state_version,
                details_json=json.dumps(observations, ensure_ascii=False),
            )
        )

    @staticmethod
    def _as_utc(value: datetime) -> datetime:
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)

    @staticmethod
    def _apply_result(
        approval: AgentApproval,
        draft: PatchDraft,
        revision: FileRevision | None,
        *,
        status: str,
    ) -> FileEditApplyResult:
        return FileEditApplyResult(
            run_id=approval.run_id,
            step_id=approval.step_id,
            patch_draft_id=draft.id,
            approval_id=approval.id,
            file_id=draft.project_file_id,
            revision_id=revision.id if revision else None,
            revision_number=revision.revision_number if revision else None,
            status=status,
        )
