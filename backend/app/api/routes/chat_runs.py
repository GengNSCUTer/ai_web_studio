"""Chat任务资源与只读事件订阅；断开订阅绝不发送取消命令。"""

import asyncio
from contextlib import nullcontext
import json
import time

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request
from fastapi.responses import StreamingResponse
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import select
from sqlalchemy.orm import sessionmaker

from app.api.deps import get_current_user, get_db
from app.core.database import SessionLocal
from app.services.chat_tool_runtime import invocation_snapshot
from app.models.chat_run import ChatRun, ChatRunEvent
from app.models.conversation import Conversation
from app.models.project import Project
from app.schemas.message import BackgroundConfirmation, ChatStreamRequest, ChatRegenerateRequest, ChatEditLastUserRequest
from app.services.chat_run_service import ChatRunService, TERMINAL
from app.services.chat_run_timeline import timeline
from app.api.resource_limits import chat_subscription_capacity
from app.services.chat_sse import encode_chat_sse

router = APIRouter(prefix="/chat/runs", tags=["chat-runs"])


def create_run(db, user, payload, kind="new"):
    run = ChatRunService(db).create(user=user, payload=payload, request_id=payload.client_request_id, kind=kind)
    return ChatRunService.snapshot(run)


@router.post("", status_code=202)
def create_chat_run(payload: ChatStreamRequest, db=Depends(get_db), user=Depends(get_current_user)):
    return create_run(db, user, payload)


@router.post("/regenerate", status_code=202)
def regenerate_chat_run(payload: ChatRegenerateRequest, db=Depends(get_db), user=Depends(get_current_user)):
    return create_run(db, user, payload, "regenerate")


@router.post("/edit", status_code=202)
def edit_chat_run(payload: ChatEditLastUserRequest, db=Depends(get_db), user=Depends(get_current_user)):
    return create_run(db, user, payload, "edit")


@router.get("")
def conversation_runs(conversation_id: str, db=Depends(get_db), user=Depends(get_current_user)):
    conversation = db.scalar(select(Conversation).where(Conversation.id == conversation_id, Conversation.user_id == user.id))
    if not conversation:
        raise HTTPException(404, "会话不存在")
    rows = db.scalars(select(ChatRun).where(ChatRun.conversation_id == conversation_id,
        ChatRun.user_id == user.id).order_by(ChatRun.created_at.desc()).limit(1)).all()
    return [ChatRunService.snapshot(row) for row in rows]


@router.get("/{run_id}")
def get_chat_run(run_id: str, db=Depends(get_db), user=Depends(get_current_user)):
    return ChatRunService.snapshot(ChatRunService(db).owned(run_id, user.id))


class GoalCommand(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action: Literal["pause", "resume", "steer"]
    revision: int = Field(strict=True, ge=0)
    instruction: str | None = Field(default=None, min_length=1, max_length=160)


@router.get("/{run_id}/goal")
def get_goal(run_id: str, db=Depends(get_db), user=Depends(get_current_user)):
    from app.services.goal_control import access
    return access(db, user.id, run_id)


@router.post("/{run_id}/goal")
def control_goal(run_id: str, payload: GoalCommand, db=Depends(get_db), user=Depends(get_current_user)):
    from app.services.goal_control import access
    return access(db, user.id, run_id, payload)


class CancelTeamTask(BaseModel):
    model_config = ConfigDict(extra="forbid")
    version: int = Field(strict=True, ge=0)
    task_id: str = Field(strict=True, min_length=2, max_length=16)

    @field_validator("task_id")
    @classmethod
    def public_task_id(cls, value):
        if not value.startswith("T") or not value.isascii() or not value[1:].isdecimal() or value[1] == "0":
            raise ValueError("任务编号无效")
        return value


@router.post("/{run_id}/team/cancel")
def cancel_team_task(run_id: str, payload: CancelTeamTask, db=Depends(get_db), user=Depends(get_current_user)):
    from app.services import agent_team, goal_control, team_budget
    from app.services.runtime_lease import aware, utcnow

    service = ChatRunService(db)
    run = service.owned(run_id, user.id, lock=True)
    if not team_budget.enabled(run):
        raise HTTPException(404, "协作任务不可用")
    goal_control._check_scope(db, run)
    if (run.status not in ("running", "waiting_tool", "queued") or run.tool_finished_at
            or run.deadline_at and aware(run.deadline_at) <= utcnow()):
        raise HTTPException(409, "协作已结束")
    try:
        board = agent_team.cancel_task(run, payload.version, payload.task_id)
    except ValueError as exc:
        raise HTTPException(409, "任务板已变化，请刷新后重试") from exc
    service._event(run, {"type": "team_board", "team_board": board})
    db.commit()
    return board


class HandoffConfirmation(BaseModel):
    model_config = ConfigDict(extra="forbid")
    confirmed: bool = Field(strict=True)
    client_request_id: str = Field(min_length=1, max_length=128, pattern=r"\S")


@router.get("/{run_id}/handoff")
def preview_handoff(run_id: str, db=Depends(get_db), user=Depends(get_current_user)):
    from app.services.chat_handoff import resolve
    return resolve(db, user.id, run_id).preview()


@router.post("/{run_id}/handoff", status_code=202)
def continue_handoff(run_id: str, payload: HandoffConfirmation, db=Depends(get_db), user=Depends(get_current_user)):
    from app.services.chat_handoff import start
    if not payload.confirmed:
        raise HTTPException(422, "请确认在新会话继续任务")
    return ChatRunService.snapshot(start(db, user, run_id, payload.client_request_id))


@router.get("/{run_id}/timeline")
def chat_run_timeline(run_id: str, after: int = Query(default=0, ge=0, le=2**31 - 1),
                      limit: int = Query(default=30, ge=1, le=50),
                      db=Depends(get_db), user=Depends(get_current_user)):
    return timeline(db, run_id, user.id, after, limit)


@router.get("/{run_id}/branches")
def branches(run_id: str, db=Depends(get_db), user=Depends(get_current_user)):
    from app.services.branch_service import detail
    return detail(db, ChatRunService(db).owned(run_id, user.id))


@router.get("/{run_id}/tool-invocations")
def get_chat_tool_invocations(run_id: str, db=Depends(get_db), user=Depends(get_current_user)):
    run = ChatRunService(db).owned(run_id, user.id)
    conversation = db.get(Conversation, run.conversation_id)
    project = db.get(Project, run.project_id) if run.project_id else None
    if (not conversation or conversation.project_id != run.project_id
            or (run.project_id and (not project or project.user_id != user.id))):
        raise HTTPException(404, "工具调用记录不存在")
    return {"status": "succeeded" if run.tool_finished_at is not None else run.status,
            "steps": invocation_snapshot(db, run)}


@router.post("/{run_id}/background")
def chat_run_background(run_id: str, payload: BackgroundConfirmation, db=Depends(get_db), user=Depends(get_current_user)):
    return ChatRunService(db).to_background(run_id, user.id, payload.background_confirmed)


@router.post("/{run_id}/cancel")
def cancel_chat_run(run_id: str, db=Depends(get_db), user=Depends(get_current_user)):
    return ChatRunService(db).cancel(run_id, user.id)


def _head(db, run_id, user_id):
    head = db.execute(select(ChatRun.status, ChatRun.event_sequence, ChatRun.events_pruned_through,
        ChatRun.conversation_id, ChatRun.assistant_message_id)
        .join(Conversation, Conversation.id == ChatRun.conversation_id)
        .where(ChatRun.id == run_id, ChatRun.user_id == user_id, Conversation.user_id == user_id)).one_or_none()
    if head is None:
        raise HTTPException(404, "任务不存在")
    return head


def _page(run_id, user_id, after, sessions):
    # 空轮询只读元数据。本批事件上界取自同一次头查询，避免把稍后提交的事件与旧状态混用。
    with sessions() as db:
        head = _head(db, run_id, user_id)
        if after >= head.events_pruned_through:
            if after < head.event_sequence:
                rows = db.scalars(select(ChatRunEvent).where(ChatRunEvent.run_id == run_id,
                    ChatRunEvent.sequence > after, ChatRunEvent.sequence <= head.event_sequence)
                    .order_by(ChatRunEvent.sequence).limit(256)).all()
                if rows:
                    return head, [(row.sequence, json.loads(row.event_json)) for row in rows]
                # 头查询与事件查询之间可能发生裁剪或删除，立即确认是否需要快照。
                head = _head(db, run_id, user_id)
                if after >= head.events_pruned_through:
                    return head, []
            elif head.status not in TERMINAL:
                return head, []
        snapshot = ChatRunService.snapshot(ChatRunService(db).owned(run_id, user_id))
        tail = snapshot["last_event_id"]
        events = [(tail, {"type": "run_snapshot", "run": snapshot})]
        # 终态随快照一起送达，不能再用相同序号发送第二帧。
        return head, events


async def subscribe_events(run_id, user_id, *, after=0, sessions=SessionLocal, listener=None):
    last_heartbeat = time.monotonic()
    delay = .25
    # 先登记唤醒，再读取已提交事件。查询期间到达的通知会保留到下一次等待。
    with listener.subscribe(run_id) if listener else nullcontext() as wake:
        while True:
            if wake is not None:
                wake.clear()
            try:
                head, rows = await asyncio.to_thread(_page, run_id, user_id, after, sessions)
            except HTTPException as exc:
                if exc.status_code == 404:
                    return
                raise
            for sequence, event in rows:
                after = sequence
                yield encode_chat_sse({**event, "event_id": sequence, "run_id": run_id},
                    event_id=f"{run_id}:{sequence}")
            if after >= head.event_sequence and head.status in TERMINAL:
                return
            if time.monotonic() - last_heartbeat >= 15:
                yield ": heartbeat\n\n"
                last_heartbeat = time.monotonic()
            if rows:
                delay = .25
                if after < head.event_sequence:
                    continue
            if wake is None:
                await asyncio.sleep(delay)
            else:
                timeout = 5 if listener.ready else delay
                try:
                    await asyncio.wait_for(wake.wait(), timeout)
                except asyncio.TimeoutError:
                    pass
            if not rows:
                delay = min(.75, delay * 1.5)


@router.get("/{run_id}/events", dependencies=[Depends(chat_subscription_capacity, scope="request")])
def chat_run_events(run_id: str, request: Request, after: int = Query(default=0, ge=0),
    format: str = Query(default="sse", pattern="^sse$"),
    last_event_id: str | None = Header(default=None), db=Depends(get_db), user=Depends(get_current_user)):
    # 连接前的归属与游标查询是同步 SQL，放在 FastAPI 工作线程；事件生成器继续异步订阅。
    head = _head(db, run_id, user.id)
    user_id = str(user.id)
    sessions = sessionmaker(bind=db.get_bind(), autoflush=False)
    db.close()
    if last_event_id:
        try:
            event_run, sequence = last_event_id.rsplit(":", 1)
            if event_run != run_id:
                raise ValueError()
            sequence = int(sequence)
            if sequence < 0:
                raise ValueError()
            after = max(after, sequence)
        except ValueError as exc:
            raise HTTPException(400, "事件游标不属于当前任务") from exc
    if after > head.event_sequence or after < 0:
        raise HTTPException(400, "事件游标超出范围")
    listener = getattr(request.app.state, "chat_event_listener", None)
    return StreamingResponse(subscribe_events(run_id, user_id, after=after, sessions=sessions, listener=listener),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache, no-transform", "X-Accel-Buffering": "no",
            "x-chat-run-id": run_id, "x-conversation-id": head.conversation_id,
            "x-assistant-message-id": head.assistant_message_id})
