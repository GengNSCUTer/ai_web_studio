from __future__ import annotations

import difflib
import hmac
import json
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models.agent_runtime import (
    AgentApproval,
    AgentArtifact,
    AgentRunAuditEvent,
    AgentRun,
    AgentStep,
    FileRevision,
    PatchDraft,
)
from app.models.conversation import Conversation
from app.models.message import Message
from app.models.project_file import ProjectFile
from app.services.chat_agent_wait import wake_chat_agent
from app.services.tools.providers.workspace_files import WorkspaceFileToolProvider
from app.services.workspace_file_provenance import content_hash, ensure_current_revision
from app.services.approval_checkpoint_service import APPROVAL_GRAPH_VERSION
from app.services.tools.catalog import ToolCatalog
from app.services.tools.credentials import ToolCredentialResolver
from app.services.tools.schemas import tool_execution_snapshot


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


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
    ) -> str:
        payload = json.dumps(
            {
                "user_id": user_id,
                "project_id": project_id,
                "tool_key": "workspace.files.apply_edit",
                "file_id": file_id,
                "old_string": old_string,
                "new_string": new_string,
                "expected_revision_id": expected_revision_id,
            },
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
        return cls._hash_text(payload)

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
            expected_revision_id=expected_revision_id,
        )
        # call_id 由 Planner 生成，跨请求重试时可能变化，不能作为幂等主键。
        # 参数哈希 + 当前基线内容哈希把“同一版本上的同一修改”稳定绑定在一起；
        # 文件版本变化后则允许生成新的冲突修复提案。
        idempotency_key = f"file-edit:{user_id}:{arguments_hash}:{self._hash_text(original)}"
        existing_run = self.db.scalars(
            select(AgentRun).where(AgentRun.idempotency_key == idempotency_key).limit(1)
        ).first()
        if existing_run:
            proposal = self._proposal_for_run(existing_run, user_id)
            if invocation_step is not None:
                link_business_receipt(invocation_step, "file_edit", proposal.approval_id)
                self.db.commit()
            return self._with_approval_graph(proposal, user_id)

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
        if len(diff_text) > self.MAX_DIFF_CHARS:
            diff_text = diff_text[: self.MAX_DIFF_CHARS].rstrip() + "\n[Diff 已截断；应用时仍校验完整内容哈希]"
        expires_at = utcnow() + timedelta(minutes=30)
        run = AgentRun(
            user_id=user_id,
            project_id=project_id,
            conversation_id=conversation_id,
            assistant_message_id=assistant_message_id,
            status="waiting_approval",
            input_json=json.dumps({"file_id": file_id, "tool_key": "workspace.files.apply_edit"}),
            planner_state_json=json.dumps({"call_id": call_id, "depends_on": depends_on or [],
                "runtime_engine": APPROVAL_GRAPH_VERSION,
                "tool_snapshot": tool_execution_snapshot(ToolCatalog().get("workspace.files.apply_edit"))}),
            idempotency_key=idempotency_key,
            state_version=1,
            current_step=1,
        )
        self.db.add(run)
        self.db.flush()
        step = AgentStep(
            run_id=run.id,
            sequence=1,
            call_id=call_id,
            tool_key="workspace.files.apply_edit",
            arguments_json=json.dumps(
                {
                    "file_id": file_id,
                    "old_string": old_string,
                    "new_string": new_string,
                    "expected_revision_id": expected_revision_id,
                },
                ensure_ascii=False,
            ),
            arguments_hash=arguments_hash,
            status="waiting_approval",
            depends_on_json=json.dumps(depends_on or []),
        )
        self.db.add(step)
        self.db.flush()
        draft = PatchDraft(
            run_id=run.id,
            step_id=step.id,
            project_file_id=file_id,
            base_revision_id=base_revision.id,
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
            step_id=step.id,
            user_id=user_id,
            action="workspace.files.apply_edit",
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
            self.db.commit()
        except IntegrityError:
            self.db.rollback()
            existing_run = self.db.scalars(
                select(AgentRun).where(AgentRun.idempotency_key == idempotency_key).limit(1)
            ).first()
            if not existing_run:
                raise
            proposal = self._proposal_for_run(existing_run, user_id)
            if invocation_step is not None:
                invocation_step = lock_business_receipt(self.db, "workspace.files.apply_edit")
                link_business_receipt(invocation_step, "file_edit", proposal.approval_id)
                self.db.commit()
            return self._with_approval_graph(proposal, user_id)
        proposal = FileEditProposal(
            run_id=run.id,
            step_id=step.id,
            patch_draft_id=draft.id,
            approval_id=approval.id,
            file_id=file_id,
            file_name=project_file.file_name,
            diff_text=diff_text,
            arguments_hash=arguments_hash,
            expires_at=expires_at,
        )
        return self._with_approval_graph(proposal, user_id)

    def _with_approval_graph(self, proposal, user_id):
        """草稿已提交后进入图等待，恢复时必须具有已验证的运行时版本。"""
        run = self.db.get(AgentRun, proposal.run_id)
        if self._file_edit_uses_graph(run) and run.status == "waiting_approval":
            from app.services.agent_graph.approval_nodes import run_approval_graph
            run_approval_graph(self, approval_id=proposal.approval_id, user_id=user_id)
        return proposal

    @staticmethod
    def _file_edit_uses_graph(run):
        engine = json.loads(run.planner_state_json or "{}").get("runtime_engine") if run else None
        if engine != APPROVAL_GRAPH_VERSION:
            raise AgentRuntimeError("unsupported_runtime_version", "未知或缺失文件审批运行时，请重新生成提案。")
        return engine == APPROVAL_GRAPH_VERSION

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
        if approval.status != "pending" or self._as_utc(approval.expires_at) <= utcnow():
            approval.status = "expired"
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
    ) -> FileEditApplyResult:
        approval = self.db.scalar(select(AgentApproval).where(
            AgentApproval.id == approval_id, AgentApproval.user_id == user_id).execution_options(populate_existing=True))
        run = self.db.get(AgentRun, approval.run_id) if approval else None
        if approval and self._file_edit_uses_graph(run) and approval.status != "consumed":
            from app.services.agent_graph.approval_nodes import run_approval_graph
            return run_approval_graph(self, approval_id=approval_id, user_id=user_id,
                decision="approve", token=approval_token, expected_state_version=expected_state_version)
        return self._apply_file_edit_business(approval_id=approval_id, user_id=user_id,
            approval_token=approval_token, expected_state_version=expected_state_version)

    def _validate_file_edit_decision(self, identity, decision, token):
        """恢复前与实际写入前都检查数据库现值，令牌不会进入图State。"""
        self.db.expire_all()
        approval = self.db.scalar(select(AgentApproval).where(
            AgentApproval.id == identity.approval_id, AgentApproval.user_id == identity.user_id).with_for_update())
        run = self.db.get(AgentRun, identity.run_id)
        if not approval or not run or approval.run_id != run.id or approval.step_id != identity.step_id:
            raise AgentRuntimeError("approval_not_found", "审批不存在。")
        if run.state_version != identity.state_version or run.status != "waiting_approval":
            raise AgentRuntimeError("approval_version_conflict", "审批版本或任务状态已变化。")
        if decision == "reject":
            if approval.status not in {"pending", "expired"}:
                raise AgentRuntimeError("approval_not_pending", "当前审批不能拒绝。")
            return
        if decision != "approve":
            raise AgentRuntimeError("invalid_approval_decision", "不支持的审批决定。")
        if approval.status != "pending" or self._as_utc(approval.expires_at) <= utcnow():
            raise AgentRuntimeError("approval_expired", "审批已失效，请重新生成编辑提案。")
        if not approval.nonce_hash or not hmac.compare_digest(self._hash_text(token or ""), approval.nonce_hash):
            raise AgentRuntimeError("invalid_approval_token", "确认挑战不匹配，请重新获取。")
        resolver = ToolCredentialResolver(self.db)
        mode = resolver.get_workspace_permission_mode(project_id=run.project_id)
        if (mode == "read_only" or not resolver.is_tool_enabled_for_workspace(
                project_id=run.project_id, tool_key="workspace.files.apply_edit")
                or (approval.decision_mode == "full_workspace_policy" and mode != "full_workspace")):
            raise AgentRuntimeError("permission_changed", "当前工作区权限已变化，拒绝应用旧提案。")
        state = json.loads(run.planner_state_json or "{}")
        if self._file_edit_uses_graph(run) and state.get("tool_snapshot") != tool_execution_snapshot(
                ToolCatalog().get("workspace.files.apply_edit")):
            raise AgentRuntimeError("tool_snapshot_mismatch", "工具定义已变化，请重新生成提案。")
        self._validate_context_scope(user_id=identity.user_id, project_id=run.project_id,
            conversation_id=run.conversation_id, assistant_message_id=run.assistant_message_id)

    def _apply_file_edit_business(self, *, approval_id, user_id, approval_token, expected_state_version=None):
        """唯一实际写入入口；图只负责何时调用，审批/CAS与版本提交仍在本短事务。"""
        self.db.expire_all()
        approval = self.db.scalars(
            select(AgentApproval)
            .where(AgentApproval.id == approval_id, AgentApproval.user_id == user_id)
            .with_for_update()
        ).first()
        if not approval:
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
            return self._apply_result(approval, draft, revision, status="applied")
        if approval.status != "pending" or self._as_utc(approval.expires_at) <= utcnow():
            approval.status = "expired"
            draft.status = "expired"
            self.db.commit()
            raise AgentRuntimeError("approval_expired", "审批已失效，请重新生成编辑提案。")
        token_hash = self._hash_text(approval_token or "")
        if not approval.nonce_hash or not hmac.compare_digest(token_hash, approval.nonce_hash):
            raise AgentRuntimeError("invalid_approval_token", "确认挑战不匹配，请重新获取。")

        run = self.db.scalars(select(AgentRun).where(AgentRun.id == approval.run_id).with_for_update()).first()
        step = self.db.scalars(select(AgentStep).where(AgentStep.id == approval.step_id).with_for_update()).first()
        project_file = self.db.scalars(
            select(ProjectFile)
            .where(ProjectFile.id == draft.project_file_id, ProjectFile.user_id == user_id)
            .with_for_update()
        ).first()
        if not run or not step or not project_file:
            raise AgentRuntimeError("runtime_state_missing", "Agent 恢复状态不完整，拒绝写入。")
        from app.services.approval_checkpoint_service import ApprovalIdentity
        self._validate_file_edit_decision(ApprovalIdentity(user_id, run.project_id, run.id, step.id,
            approval_id, expected_state_version if expected_state_version is not None else run.state_version),
            "approve", approval_token)
        if project_file.project_id != run.project_id or WorkspaceFileToolProvider.is_sensitive_file_name(project_file.file_name):
            raise AgentRuntimeError("file_scope_changed", "文件范围或敏感级别已变化，拒绝应用提案。")
        if approval.arguments_hash != step.arguments_hash or approval.arguments_hash != draft.arguments_hash:
            raise AgentRuntimeError("arguments_changed", "审批参数哈希不一致，拒绝写入。")
        args = json.loads(step.arguments_json)
        if self._arguments_hash(user_id=user_id, project_id=run.project_id, file_id=draft.project_file_id,
                old_string=draft.old_string, new_string=draft.new_string,
                expected_revision_id=args.get("expected_revision_id")) != approval.arguments_hash:
            raise AgentRuntimeError("arguments_changed", "提案原始参数已变化，拒绝写入。")
        current = project_file.parsed_text or ""
        latest_revision = self.db.scalar(select(FileRevision.id).where(FileRevision.project_file_id == project_file.id)
            .order_by(FileRevision.revision_number.desc()).limit(1))
        if self._hash_text(current) != draft.base_content_hash or latest_revision != draft.base_revision_id:
            run.status = "conflict"
            step.status = "conflict"
            step.error_code = "file_revision_conflict"
            step.error_message = "文件在审批期间已发生变化，未覆盖新版本。"
            draft.status = "conflict"
            approval.status = "expired"
            run.state_version += 1
            self._record_audit(run, step, [{"type": "file_revision_conflict", "draft_id": draft.id}])
            wake_chat_agent(self.db, approval.user_id, "approval", approval.id)
            self.db.commit()
            raise AgentRuntimeError("file_revision_conflict", "文件已变化，请重新读取并生成 Diff。")
        if draft.old_string:
            if current.count(draft.old_string) != 1:
                raise AgentRuntimeError("edit_no_longer_unique", "old_string 已不再唯一，拒绝写入。")
            updated = current.replace(draft.old_string, draft.new_string, 1)
        else:
            # 只有历史版本恢复可以创建空 old_string 的完整替换提案；
            # base_content_hash 与 proposed_content_hash 仍提供双重 CAS 校验。
            updated = draft.new_string
        if self._hash_text(updated) != draft.proposed_content_hash:
            raise AgentRuntimeError("proposed_hash_mismatch", "提案内容哈希不一致，拒绝写入。")

        revision_number = int(
            self.db.scalar(
                select(func.coalesce(func.max(FileRevision.revision_number), 0)).where(
                    FileRevision.project_file_id == project_file.id
                )
            )
            or 0
        ) + 1
        project_file.parsed_text = updated
        revision = FileRevision(
            project_file_id=project_file.id,
            revision_number=revision_number,
            content_hash=draft.proposed_content_hash,
            parsed_text=updated,
            created_by=(
                "agent_trusted_workspace_edit"
                if approval.decision_mode == "full_workspace_policy"
                else "agent_approved_edit"
            ),
            source_run_id=run.id,
            source_step_id=step.id,
        )
        self.db.add(revision)
        draft.status = "applied"
        draft.applied_at = utcnow()
        approval.status = "consumed"
        approval.consumed_at = utcnow()
        approval.nonce_hash = None
        step.status = "succeeded"
        step.attempts = (step.attempts or 0) + 1
        step.result_json = json.dumps(
            {"file_id": project_file.id, "revision_number": revision_number, "content_hash": revision.content_hash}
        )
        step.finished_at = utcnow()
        run.status = "succeeded"
        run.finished_at = utcnow()
        run.state_version += 1
        self.db.flush()
        self._record_audit(
            run,
            step,
            [{"type": "file_edit_applied", "revision_id": revision.id, "revision_number": revision_number}],
        )
        wake_chat_agent(self.db, approval.user_id, "approval", approval.id)
        self.db.commit()
        return self._apply_result(approval, draft, revision, status="applied")

    def reject_approval(self, *, approval_id: str, user_id: str, expected_state_version=None) -> FileEditApplyResult:
        approval = self.db.scalar(select(AgentApproval).where(
            AgentApproval.id == approval_id, AgentApproval.user_id == user_id).execution_options(populate_existing=True))
        run = self.db.get(AgentRun, approval.run_id) if approval else None
        if approval and self._file_edit_uses_graph(run) and approval.status not in {"rejected", "consumed"}:
            from app.services.agent_graph.approval_nodes import run_approval_graph
            return run_approval_graph(self, approval_id=approval_id, user_id=user_id,
                decision="reject", expected_state_version=expected_state_version)
        return self._reject_file_edit_business(approval_id=approval_id, user_id=user_id,
            expected_state_version=expected_state_version)

    def _reject_file_edit_business(self, *, approval_id, user_id, expected_state_version=None):
        self.db.expire_all()
        approval = self.db.scalars(
            select(AgentApproval)
            .where(AgentApproval.id == approval_id, AgentApproval.user_id == user_id)
            .with_for_update()
        ).first()
        if not approval:
            raise AgentRuntimeError("approval_not_found", "审批不存在。")
        draft = self.db.scalars(select(PatchDraft).where(PatchDraft.step_id == approval.step_id)).first()
        step = self.db.get(AgentStep, approval.step_id)
        run = self.db.get(AgentRun, approval.run_id)
        if approval.status == "consumed":
            raise AgentRuntimeError("already_consumed", "已应用的编辑不能再拒绝。")
        if approval.status == "rejected" and draft:
            return self._apply_result(approval, draft, None, status="rejected")
        if run:
            from app.services.approval_checkpoint_service import ApprovalIdentity
            self._validate_file_edit_decision(ApprovalIdentity(user_id, run.project_id, run.id, approval.step_id,
                approval_id, expected_state_version if expected_state_version is not None else run.state_version), "reject", "")
        approval.status = "rejected"
        approval.nonce_hash = None
        if draft:
            draft.status = "rejected"
        if step:
            step.status = "cancelled"
            step.finished_at = utcnow()
        if run:
            run.status = "cancelled"
            run.finished_at = utcnow()
            run.state_version += 1
            self._record_audit(run, step, [{"type": "approval_rejected"}])
        wake_chat_agent(self.db, approval.user_id, "approval", approval.id)
        self.db.commit()
        if not draft:
            raise AgentRuntimeError("draft_missing", "编辑提案不存在。")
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
        if self._hash_text(current) == revision.content_hash:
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
        )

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
        steps = list(self.db.scalars(select(AgentStep).where(AgentStep.run_id == run.id).order_by(AgentStep.sequence)).all())
        audit_event = self.db.scalars(
            select(AgentRunAuditEvent)
            .where(AgentRunAuditEvent.run_id == run.id)
            .order_by(AgentRunAuditEvent.state_version.desc())
            .limit(1)
        ).first()
        approvals = list(self.db.scalars(select(AgentApproval).where(AgentApproval.run_id == run.id)).all())
        drafts = list(self.db.scalars(select(PatchDraft).where(PatchDraft.run_id == run.id)).all())
        artifacts = list(self.db.scalars(select(AgentArtifact).where(AgentArtifact.run_id == run.id)).all())
        return {"run": run, "steps": steps, "latest_audit_event": audit_event, "approvals": approvals, "drafts": drafts,
                "artifacts": artifacts}

    def _ensure_current_revision(self, project_file: ProjectFile) -> FileRevision:
        return ensure_current_revision(db=self.db, project_file=project_file)

    def _proposal_for_run(self, run: AgentRun, user_id: str) -> FileEditProposal:
        if run.user_id != user_id:
            raise AgentRuntimeError("run_not_found", "Agent Run 不存在。")
        step = self.db.scalars(select(AgentStep).where(AgentStep.run_id == run.id).limit(1)).first()
        draft = self.db.scalars(select(PatchDraft).where(PatchDraft.run_id == run.id).limit(1)).first()
        approval = self.db.scalars(select(AgentApproval).where(AgentApproval.run_id == run.id).limit(1)).first()
        project_file = self.db.get(ProjectFile, draft.project_file_id) if draft else None
        if not step or not draft or not approval or not project_file:
            raise AgentRuntimeError("runtime_state_missing", "Agent Run 状态不完整。")
        return FileEditProposal(
            run_id=run.id,
            step_id=step.id,
            patch_draft_id=draft.id,
            approval_id=approval.id,
            file_id=draft.project_file_id,
            file_name=project_file.file_name,
            diff_text=draft.diff_text,
            arguments_hash=draft.arguments_hash,
            expires_at=draft.expires_at,
        )

    def _record_audit(self, run: AgentRun, step: AgentStep | None, observations: list[dict[str, Any]]) -> None:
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
