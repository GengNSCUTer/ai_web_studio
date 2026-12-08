"""将本地业务回执与调用步骤放在同一个短事务中。"""

from contextvars import ContextVar
import json

from app.models.agent_runtime import AgentApproval, AgentRun, FileRevision, PatchDraft
from app.models.plugin import SandboxJob
from app.services.chat_tool_operations import find_operation, save_operation
from app.services.runtime_lease import aware, utcnow
from app.services.tools.schemas import ExternalSource, ToolCallResult, ToolTraceEvent, redact_sensitive_text
from sqlalchemy import select


current_business_invocation = ContextVar("current_business_invocation", default=None)


def lock_business_receipt(db, tool_key):
    invocation = current_business_invocation.get()
    if invocation is None or invocation[2] != tool_key:
        return None
    journal, step_id, _ = invocation
    return journal.lock_business_step(db, step_id)


def link_business_receipt(step, kind, ref):
    if step is not None:
        step.business_receipt = {"kind": kind, "id": ref}
        save_operation(step)


def restore_business_receipt(db, run, call, receipt):
    """根据业务当前状态构造观察，避免重进已提交的业务入口。"""
    if not isinstance(receipt, dict):
        return None
    kind, reference = receipt.get("kind"), receipt.get("id")
    metadata = {"call_id": call.call_id, "tool_key": call.tool_key}
    if kind in {"sandbox_workspace", "sandbox_cancel"}:
        from app.services.sandbox_service import SandboxService

        service = SandboxService(db)
        try:
            job = service.get(run.user_id, reference) if kind == "sandbox_cancel" else None
            row = service.workspace.lock(run.user_id, job.session_id if job else reference, task_id=run.id, for_tool=True, lock=False)
            if row.project_id != run.project_id:
                return None
            service.workspace.authorize_inputs(row)
        except (ValueError, OSError):
            return None
        metadata.update(session_id=row.id, version=row.workspace_version)
        if job:
            metadata.update(job_id=job.id, status=job.status)
        source = ExternalSource("sandbox_workspace", "sandbox", "沙箱操作回执", "已记录此前的沙箱操作。", metadata=metadata)
        return ToolCallResult(call, "success", [source], 0, quality_status="valid", retryable=False), []
    if kind == "sandbox":
        job = db.get(SandboxJob, reference, populate_existing=True)
        if not job or (job.user_id, job.project_id) != (run.user_id, run.project_id):
            return None
        from app.services.sandbox_service import SandboxService
        try:
            SandboxService(db).authorize_observation(job)
        except ValueError:
            return None
        return sandbox_job_outcome(call, job.id, job.status, job.session_id)
    if kind == "rendered_file" and call.tool_key == "agent.artifacts.render":
        from app.services.agent_artifact_store import AgentArtifactStore, ArtifactStoreError
        from app.services.tools.providers.agent_artifacts import AgentArtifactToolProvider

        artifact = AgentArtifactStore(db).get(run.user_id, reference, project_id=run.project_id or "global")
        step = find_operation(run, artifact.step_id) if artifact else None
        if not artifact or artifact.artifact_type != "rendered_file" or not step:
            return None
        if artifact.prompt_state != "stored" or step.tool_key != call.tool_key:
            return None
        try:
            AgentArtifactStore.validate_scope(run, step, artifact)
            AgentArtifactStore.verify_content(artifact)
            payload = json.loads(artifact.content_json)
            source = AgentArtifactToolProvider.rendered_source(artifact.id, payload["file_name"], payload["format"])
        except (ArtifactStoreError, ValueError, KeyError, TypeError):
            return None
        return ToolCallResult(call, "success", [source], 0, quality_status="valid"), [
            ToolTraceEvent("tool_call_end", {**metadata, "artifact_id": artifact.id})]
    if kind != "file_edit":
        return None
    approval = db.get(AgentApproval, reference, populate_existing=True)
    edit = db.get(AgentRun, approval.run_id) if approval else None
    if not edit or approval.user_id != run.user_id or (edit.user_id, edit.project_id) != (run.user_id, run.project_id):
        return None
    draft = db.scalar(select(PatchDraft).where(PatchDraft.step_id == approval.step_id))
    if not draft or draft.project_file_id != call.arguments.get("file_id"):
        return None
    metadata.update(file_id=draft.project_file_id, run_id=edit.id, step_id=approval.step_id)
    if approval.status == "consumed" and draft.status == "applied":
        revision = db.scalar(select(FileRevision).where(FileRevision.source_step_id == approval.step_id,
                                                       FileRevision.project_file_id == draft.project_file_id))
        if not revision:
            return None
        metadata.update(revision_id=revision.id, revision_number=revision.revision_number, applied=True,
                        base_read_verified=call.arguments.get("expected_revision_id") == draft.base_revision_id)
        fields = ("file_id", "revision_id", "revision_number", "applied")
        source = ExternalSource("workspace_file_revision", "workspace", "文件版本已提交", "已核对原有写入回执。",
                                metadata={**metadata, "raw": {key: metadata[key] for key in fields}})
        return ToolCallResult(call, "success", [source], 0, quality_status="valid"), [ToolTraceEvent("tool_call_end", metadata)]
    if approval.status != "pending" or aware(approval.expires_at) <= utcnow():
        return None
    metadata.update(approval_id=approval.id, patch_draft_id=draft.id, applied=False, status="waiting_approval",
                    diff_text=redact_sensitive_text(draft.diff_text), expires_at=approval.expires_at.isoformat(),
                    arguments_hash=approval.arguments_hash)
    source = ExternalSource("workspace_file_edit_approval", "workspace", "修改提案等待确认", metadata["diff_text"],
                            metadata=metadata)
    return ToolCallResult(call, "confirmation_required", [source], 0, result_semantics="approval_draft",
                          quality_status="valid", retryable=False), [ToolTraceEvent("tool_confirmation_required", metadata)]


def sandbox_job_outcome(call, job_id, state, session_id):
    """同一 Job 的提交和回执恢复共用等待状态。"""
    payload = {"call_id": call.call_id, "tool_key": call.tool_key, "job_id": job_id, "status": state}
    if session_id:
        payload["session_id"] = session_id
    if state == "awaiting_approval":
        status, event = "confirmation_required", "sandbox_confirmation_required"
        payload["reason"] = "请打开预览批准后执行。"
    elif state in {"queued", "running"}:
        status, event = "execution_pending", "tool_execution_pending"
        payload["reason"] = "已授权，正在等待沙箱执行结果。"
    else:
        status, event = ("success" if state == "succeeded" else "error"), "tool_call_end"
    source = ExternalSource("sandbox_approval", "sandbox", "隔离执行任务",
                            f"任务 {job_id} 状态为 {state}。", metadata=payload)
    return ToolCallResult(call, status, [source], 0, result_semantics="approval_draft",
                          quality_status="valid", retryable=False), [ToolTraceEvent(event, payload)]
