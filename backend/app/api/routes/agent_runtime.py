from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.api.deps import get_current_user, get_db
from app.models.user import User
from app.models.agent_runtime import AgentRun, AgentApproval
from app.schemas.agent_runtime import (
    AgentApprovalResponse,
    AgentArtifactResponse,
    AgentOutboxEventResponse,
    AgentRunResponse,
    AgentRunSnapshotResponse,
    AgentStepResponse,
    ApprovalApplyRequest,
    ApprovalChallengeResponse,
    DurableToolRunRequest,
    DurableHandoffPreviewRequest,
    DurableHandoffPreviewResponse,
    DurableHandoffConfirmRequest,
    FileEditApplyResponse,
    FileEditProposalResponse,
    FileRevisionResponse,
    FileRevisionRestoreRequest,
    PatchDraftResponse,
)
from app.services.durable_tool_runtime import DurableToolRunService, DurableToolRuntimeError
from app.services.artifact_delivery_service import ArtifactDeliveryError, ArtifactDeliveryService, SAVE_ACTION
from app.services.agent_runtime_service import AgentRuntimeError, AgentRuntimeService
from app.services.durable_handoff_service import DurableHandoffError, DurableHandoffService
from app.services.durable_audit_service import DurableAuditError, DurableAuditService


router = APIRouter(prefix="/agent-runtime", tags=["agent-runtime"])


def _http_error(exc: AgentRuntimeError) -> HTTPException:
    not_found = {
        "approval_not_found",
        "run_not_found",
        "draft_missing",
        "file_not_found",
        "conversation_not_found",
        "assistant_message_not_found",
    }
    code = status.HTTP_404_NOT_FOUND if exc.code in not_found else status.HTTP_409_CONFLICT
    return HTTPException(status_code=code, detail={"code": exc.code, "message": str(exc)})


def _durable_http_error(exc: DurableToolRuntimeError) -> HTTPException:
    not_found = {
        "unknown_tool",
        "project_not_found",
        "conversation_not_found",
        "assistant_message_not_found",
    }
    code = status.HTTP_404_NOT_FOUND if exc.code in not_found else status.HTTP_409_CONFLICT
    return HTTPException(status_code=code, detail={"code": exc.code, "message": str(exc)})


def _handoff_http_error(exc: DurableHandoffError) -> HTTPException:
    not_found = {"project_not_found", "conversation_not_found", "assistant_message_not_found", "unknown_tool"}
    code = status.HTTP_404_NOT_FOUND if exc.code in not_found else status.HTTP_409_CONFLICT
    return HTTPException(status_code=code, detail={"code": exc.code, "message": str(exc)})


def _audit_http_error(exc: DurableAuditError) -> HTTPException:
    return HTTPException(status_code=404, detail={"code": "run_not_found", "message": str(exc)})


@router.get("/runs", response_model=list[AgentRunResponse])
def list_agent_runs(
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> list[AgentRunResponse]:
    return [
        AgentRunResponse.model_validate(run)
        for run in AgentRuntimeService(db).list_runs(user_id=current_user.id)
    ]


@router.get("/runs/{run_id}", response_model=AgentRunSnapshotResponse)
def get_agent_run(
    run_id: str,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> AgentRunSnapshotResponse:
    snapshot = DurableToolRunService(db).get_run_snapshot(run_id=run_id, user_id=current_user.id)
    if snapshot is None:
        snapshot = AgentRuntimeService(db).get_run_snapshot(run_id=run_id, user_id=current_user.id)
    if not snapshot:
        raise HTTPException(status_code=404, detail="Agent Run not found")
    event = snapshot["latest_audit_event"]
    audit_payload = None
    if event:
        # 详情只公开业务动作类型，实际输入、输出和错误原文不从执行状态回显。
        audit_payload = {"id": event.id, "step_sequence": event.step_sequence,
                         "state_version": event.state_version, "created_at": event.created_at,
                         "event_types": event.event_types()}
    return AgentRunSnapshotResponse(
        run=AgentRunResponse.model_validate(snapshot["run"]),
        steps=[AgentStepResponse.model_validate(item) for item in snapshot["steps"]],
        latest_audit_event=audit_payload,
        approvals=[AgentApprovalResponse.model_validate(item) for item in snapshot.get("approvals", [])],
        drafts=[PatchDraftResponse.model_validate(item) for item in snapshot.get("drafts", [])],
        artifacts=[AgentArtifactResponse.model_validate(item) for item in snapshot.get("artifacts", [])],
        outbox_events=[AgentOutboxEventResponse.model_validate(item) for item in snapshot.get("outbox_events", [])],
    )


@router.get("/tool-runs/{run_id}/audit.jsonl")
def export_durable_run_audit(
    run_id: str,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> Response:
    """下载当前用户 Durable Run 的脱敏 JSONL 审计记录。"""
    try:
        content = DurableAuditService(db).export_jsonl(run_id=run_id, user_id=current_user.id)
    except DurableAuditError as exc:
        raise _audit_http_error(exc) from exc
    return Response(
        content=content,
        media_type="application/x-ndjson",
        headers={
            "Content-Disposition": f'attachment; filename="agent-run-{run_id}.jsonl"',
            "Cache-Control": "no-store",
        },
    )


@router.post("/tool-runs", response_model=AgentRunResponse, status_code=status.HTTP_202_ACCEPTED)
def enqueue_durable_tool_run(
    payload: DurableToolRunRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> AgentRunResponse:
    try:
        run = DurableToolRunService(db).enqueue(
            user_id=current_user.id,
            project_id=payload.project_id,
            conversation_id=payload.conversation_id,
            assistant_message_id=payload.assistant_message_id,
            idempotency_key=payload.idempotency_key,
            skill_key=payload.skill_key,
            max_attempts=payload.max_attempts,
            calls=[call.model_dump() for call in payload.calls],
        )
    except DurableToolRuntimeError as exc:
        raise _durable_http_error(exc) from exc
    return AgentRunResponse.model_validate(run)


@router.get("/tool-runs", response_model=list[AgentRunResponse])
def list_durable_tool_runs(
    run_status: str | None = Query(default=None, alias="status"),
    limit: int = Query(default=50, ge=1, le=100),
    offset: int = Query(default=0, ge=0, le=100000),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> list[AgentRunResponse]:
    if run_status and run_status not in {"queued", "running", "succeeded", "failed", "dead_letter", "cancelled"}:
        raise HTTPException(status_code=422, detail="不支持的任务状态。")
    query = select(AgentRun).where(
        AgentRun.user_id == current_user.id,
        AgentRun.runtime_kind == "durable_tool_workflow",
    )
    if run_status:
        query = query.where(AgentRun.status == run_status)
    runs = db.scalars(query.order_by(AgentRun.created_at.desc(), AgentRun.id.desc()).offset(offset).limit(limit)).all()
    return [AgentRunResponse.model_validate(run) for run in runs]


@router.post("/tool-handoffs/preview", response_model=DurableHandoffPreviewResponse)
def preview_durable_handoff(
    payload: DurableHandoffPreviewRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> DurableHandoffPreviewResponse:
    try:
        preview = DurableHandoffService(db).preview(
            user_id=current_user.id,
            project_id=payload.project_id,
            conversation_id=payload.conversation_id,
            assistant_message_id=payload.assistant_message_id,
            calls=[call.model_dump() for call in payload.calls],
            skill_key=payload.skill_key,
            max_attempts=payload.max_attempts,
        )
    except DurableHandoffError as exc:
        raise _handoff_http_error(exc) from exc
    return DurableHandoffPreviewResponse(
        handoff_token=preview.handoff_token,
        expires_at=preview.expires_at,
        skill_key=preview.skill_key,
        skill_display_name=preview.skill_display_name,
        tool_calls=preview.tool_calls,
        max_attempts=preview.max_attempts,
        existing_run_id=preview.existing_run_id,
        existing_run_status=preview.existing_run_status,
        existing_artifact_count=preview.existing_artifact_count,
        safety_notice="仅低风险只读工具可进入可恢复任务；确认后才会创建 Agent Run，普通 Chat 不会自动后台化。",
    )


@router.post("/tool-handoffs/confirm", response_model=AgentRunResponse, status_code=status.HTTP_202_ACCEPTED)
def confirm_durable_handoff(
    payload: DurableHandoffConfirmRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> AgentRunResponse:
    try:
        run = DurableHandoffService(db).confirm(
            user_id=current_user.id,
            handoff_token=payload.handoff_token,
        )
    except DurableHandoffError as exc:
        raise _handoff_http_error(exc) from exc
    return AgentRunResponse.model_validate(run)


@router.post("/tool-runs/{run_id}/steps/{step_id}/replay", response_model=AgentRunResponse)
def replay_durable_dead_letter(
    run_id: str,
    step_id: str,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> AgentRunResponse:
    try:
        run = DurableToolRunService(db).replay_dead_letter(
            run_id=run_id,
            step_id=step_id,
            user_id=current_user.id,
        )
    except DurableToolRuntimeError as exc:
        raise _durable_http_error(exc) from exc
    return AgentRunResponse.model_validate(run)


@router.post("/tool-runs/reconcile")
def reconcile_durable_tool_runs(
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> dict[str, int]:
    return {"restored_steps": DurableToolRunService(db).reconcile_orphaned_steps(user_id=current_user.id)}


@router.get("/metrics")
def get_agent_runtime_metrics(
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> dict[str, object]:
    return DurableToolRunService(db).metrics(user_id=current_user.id)


@router.get("/files/{file_id}/revisions", response_model=list[FileRevisionResponse])
def list_file_revisions(
    file_id: str,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> list[FileRevisionResponse]:
    try:
        revisions = AgentRuntimeService(db).list_file_revisions(file_id=file_id, user_id=current_user.id)
    except AgentRuntimeError as exc:
        raise _http_error(exc) from exc
    return [FileRevisionResponse.model_validate(item) for item in revisions]


@router.post(
    "/files/{file_id}/revisions/{revision_id}/restore",
    response_model=FileEditProposalResponse,
    status_code=status.HTTP_202_ACCEPTED,
)
def propose_file_revision_restore(
    file_id: str,
    revision_id: str,
    payload: FileRevisionRestoreRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> FileEditProposalResponse:
    try:
        proposal = AgentRuntimeService(db).propose_file_restore(
            file_id=file_id,
            revision_id=revision_id,
            user_id=current_user.id,
            conversation_id=payload.conversation_id,
            assistant_message_id=payload.assistant_message_id,
        )
    except AgentRuntimeError as exc:
        raise _http_error(exc) from exc
    return FileEditProposalResponse(**proposal.__dict__)


@router.post(
    "/approvals/{approval_id}/challenge",
    response_model=ApprovalChallengeResponse,
)
def issue_approval_challenge(
    approval_id: str,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> ApprovalChallengeResponse:
    try:
        token = AgentRuntimeService(db).issue_approval_challenge(
            approval_id=approval_id,
            user_id=current_user.id,
        )
    except AgentRuntimeError as exc:
        raise _http_error(exc) from exc
    # token 只在这一次响应中返回；数据库和 Tool Trace 只保存 SHA-256。
    approval = db.get(AgentApproval, approval_id)
    run = db.get(AgentRun, approval.run_id) if approval else None
    return ApprovalChallengeResponse(approval_id=approval_id, approval_token=token,
                                     state_version=run.state_version if run else None)


@router.get("/approvals/{approval_id}", response_model=AgentApprovalResponse)
def get_approval(
    approval_id: str,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> AgentApprovalResponse:
    # 历史Tool事件不能代表当前审批状态；这里只返回当前用户的轻量元数据，不返回令牌或Diff。
    approval = db.scalar(select(AgentApproval).join(AgentRun, AgentRun.id == AgentApproval.run_id).where(
        AgentApproval.id == approval_id, AgentApproval.user_id == current_user.id, AgentRun.user_id == current_user.id))
    if not approval:
        raise HTTPException(404, "审批不存在。")
    return AgentApprovalResponse.model_validate(approval)


@router.post("/approvals/{approval_id}/apply", response_model=FileEditApplyResponse | dict[str, object])
def apply_approval(
    approval_id: str,
    payload: ApprovalApplyRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> FileEditApplyResponse | dict[str, object]:
    approval = db.scalar(select(AgentApproval).where(AgentApproval.id == approval_id, AgentApproval.user_id == current_user.id))
    if approval and approval.action == SAVE_ACTION:
        try:
            return ArtifactDeliveryService(db).decide(current_user.id, approval_id, token=payload.approval_token,
                                                      expected_state_version=payload.expected_state_version)
        except ArtifactDeliveryError as exc:
            db.rollback()
            raise HTTPException(409, str(exc)) from exc
    if approval and approval.action == "documents.save_to_workspace":
        from app.services.document_task_service import DocumentTaskService, DocumentTaskError
        try:
            return DocumentTaskService(db).approve(current_user.id, approval_id, payload.approval_token,
                                                   expected_state_version=payload.expected_state_version)
        except DocumentTaskError as exc:
            db.rollback()
            raise HTTPException(409, str(exc)) from exc
    try:
        result = AgentRuntimeService(db).apply_approved_file_edit(
            approval_id=approval_id,
            user_id=current_user.id,
            approval_token=payload.approval_token,
            expected_state_version=payload.expected_state_version,
        )
    except AgentRuntimeError as exc:
        raise _http_error(exc) from exc
    return FileEditApplyResponse(**result.__dict__)


@router.post("/approvals/{approval_id}/reject", response_model=FileEditApplyResponse | dict[str, object])
def reject_approval(
    approval_id: str,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> FileEditApplyResponse | dict[str, object]:
    approval = db.scalar(select(AgentApproval).where(AgentApproval.id == approval_id, AgentApproval.user_id == current_user.id))
    if approval and approval.action == SAVE_ACTION:
        try:
            return ArtifactDeliveryService(db).decide(current_user.id, approval_id)
        except ArtifactDeliveryError as exc:
            db.rollback()
            raise HTTPException(409, str(exc)) from exc
    if approval and approval.action == "documents.save_to_workspace":
        from app.services.document_task_service import DocumentTaskService, DocumentTaskError
        try:
            return DocumentTaskService(db).reject_workspace_save(current_user.id, approval_id)
        except DocumentTaskError as exc:
            db.rollback()
            raise HTTPException(409, str(exc)) from exc
    try:
        result = AgentRuntimeService(db).reject_approval(
            approval_id=approval_id,
            user_id=current_user.id,
        )
    except AgentRuntimeError as exc:
        raise _http_error(exc) from exc
    return FileEditApplyResponse(**result.__dict__)
