"""Chat任务控制面：短事务创建、领取、正文/事件提交和取消裁决。"""

import asyncio
import json
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from uuid import uuid4

from fastapi import HTTPException
from sqlalchemy import delete, func, or_, select, update

from app.core.config import settings
from app.models.chat_run import ChatRun, ChatRunEvent, ChatRunMemoryTrigger
from app.models.conversation import Conversation
from app.models.message import Message
from app.models.personal import PersonalTask
from app.models.observability import ChatRuntimeMetric
from app.models.user_setting import UserSetting
from app.repositories.message_repo import MessageGenerationConflict
from app.services.chat_agent_wait import wait_metadata, wait_states
from app.services import goal_control
from app.services.chat_execution_service import ChatExecutionService
from app.services.context_governance_service import ContextBudgetExceeded
from app.services.resource_quota_service import exhausted, quota_lock
from app.services.runtime_lease import aware, owns_live_lease, utcnow

ACTIVE = ("queued", "running", "waiting_tool", "cancel_requested")
TERMINAL = ("succeeded", "cancelled", "failed", "expired", "interrupted")
LEASE_SECONDS = 45
MAX_WORKER_ATTEMPTS = 3
MAX_GENERATION_ATTEMPTS = 2
PROVIDER_ERRORS = {
    "provider_empty_response": "模型未返回有效正文，请重新生成。",
    "provider_busy": "模型服务暂时繁忙，请稍后重试。",
    "provider_refused": "模型拒绝回答本次请求，请调整问题后重试。",
    "provider_stream_invalid": "模型返回了无法识别的响应，本轮未正常完成。",
    "provider_stream_incomplete": "模型响应中断，未收到完整的结束信号。",
}

SUMMARY_BLOCK_CODES = frozenset({"context_summary_rebuilding", "context_summary_rebuild_failed"})


def _run_options(run):
    return json.loads(run.request_json).get("payload", {})


def _plain_chat(options, *, mode="quick_chat"):
    return options.get("tool_run_mode", "quick_chat") == mode and not any(options.get(key) for key in (
        "question_history_project_id", "public_query", "web_search_enabled", "knowledge_base_id", "knowledge_base_ids", "skill_key", "mcp_resources"))


def _can_answer_current_turn(run):
    return (run.status == "failed" and run.error_code in SUMMARY_BLOCK_CODES and _plain_chat(_run_options(run)))


@dataclass(frozen=True)
class ChatClaim:
    run_id: str
    owner: str
    version: int
    deadline_at: datetime | None = None


class ChatLeaseLost(asyncio.CancelledError):
    """保留为独立控制异常，防止被模型/工具普通失败兜底吞掉。"""


class ChatRunOutputBudgetExceeded(ValueError):
    """写入本地正文或事件日志时超出任务预算。"""


def public_progress(run):
    return json.loads(run.public_progress_json or '{"steps":[],"waits":[],"artifact_ids":[],"usage":{}}')


class ChatRunService:
    def __init__(self, db):
        self.db = db

    def create(self, *, user, payload, request_id=None, kind="new", schedule_id=None, scheduled_at=None, commit=True):
        mode = getattr(payload, "execution_mode", "interactive")
        parallel = getattr(payload, "parallel_analysis", False)
        team = getattr(payload, "team_mode", False)
        if team:
            from app.services import team_budget
            from app.services.tools.action_guard import artifact_requested
            from app.services.tools.file_edit_intent import edit_requested
            if not team_budget.available(user.id):
                raise HTTPException(403, "自主协作未开放")
            if (parallel or kind != "new" or schedule_id or not payload.conversation_id
                    or not _plain_chat(payload.model_dump(exclude={"knowledge_base_id", "knowledge_base_ids"}), mode="auto")
                    or payload.attachments
                    or edit_requested(payload.content) or artifact_requested(payload.content)):
                raise HTTPException(422, "自主协作仅支持已有工作区会话中的 Auto 只读资料核查")
        if getattr(payload, "public_query", None) is not None:
            from app.services.research_scope import safe_topic
            if not payload.web_search_enabled or not safe_topic(payload.public_query):
                raise HTTPException(422, "请启用联网并单独填写不含隐私信息的公开检索主题。")
        if schedule_id is not None:
            if (mode != "background" or kind != "new" or not schedule_id or not payload.conversation_id
                    or not _plain_chat(payload.model_dump(), mode="auto" if parallel else "quick_chat")
                    or payload.attachments or payload.system_prompt):
                raise HTTPException(422, "计划来源或执行范围无效")
            if scheduled_at is not None:
                if scheduled_at.tzinfo is None:
                    raise HTTPException(422, "计划触发时间缺少时区")
                scheduled_at = scheduled_at.astimezone(timezone.utc)
        elif scheduled_at is not None or (mode == "background" and payload.background_confirmed is not True):
            raise HTTPException(422, "后台执行须先确认")
        if not commit and not payload.conversation_id:
            raise HTTPException(422, "事务内创建需要指定会话")
        request_id = request_id or str(uuid4())
        if not schedule_id and request_id.startswith(("scheduled:", "manual:")):
            raise HTTPException(422, "请求标识使用了计划保留前缀")
        if not 1 <= len(request_id) <= 128:
            raise HTTPException(422, "请求标识长度不合法")
        request = {"kind": kind, "payload": payload.model_dump(mode="json", exclude={"client_request_id", "background_confirmed"})}
        # 默认值和确认动作不进入旧请求指纹，转后台也不改写原始请求。
        history_project = request["payload"].get("question_history_project_id")
        if history_project is None:
            request["payload"].pop("question_history_project_id", None)
        elif (kind != "new" or mode != "interactive" or schedule_id or team or parallel
              or payload.skill_key or payload.tool_run_mode != "auto" or not payload.conversation_id):
            raise HTTPException(422, "仅支持本工作区普通 Auto 消息补查问题")
        if not team:
            request["payload"].pop("team_mode", None)
        if not parallel:
            request["payload"].pop("parallel_analysis", None)
        if request["payload"].get("public_query") is None:
            request["payload"].pop("public_query", None)
        if mode == "interactive":
            request["payload"].pop("execution_mode", None)
        if schedule_id:
            request.update(schedule_id=schedule_id, scheduled_at=scheduled_at.isoformat() if scheduled_at else None)
        if request["payload"].get("history_mode") == "complete":
            request["payload"].pop("history_mode")
        encoded = json.dumps(request, ensure_ascii=False, sort_keys=True)
        service = ChatExecutionService(db=self.db, current_user=user)
        # 默认设置可能首次创建并提交，必须先完成，再进入消息/Run原子事务。
        defaults = (service.setting_service.get_or_create_user_settings(user.id)
                    if kind == "new" and not payload.conversation_id and not parallel else None)
        quota_lock(self.db, user.id)
        previous = self.db.scalar(select(ChatRun).where(ChatRun.user_id == user.id,
            ChatRun.client_request_id == request_id))
        if previous:
            if previous.request_json != encoded:
                raise HTTPException(409, "相同请求标识不能用于不同任务")
            return previous
        if history_project:
            from app.services.question_history import ordinary_conversation
            if not ordinary_conversation(self.db, user.id, history_project, payload.conversation_id):
                raise HTTPException(409, "当前会话不在授权范围")
        if parallel or team:
            from app.services.branch_service import enabled as parallel_enabled
            from app.models.project import Project
            if parallel and not parallel_enabled(user.id):
                raise HTTPException(403, "并行分析未开放")
            project = self.db.scalar(select(Project.id).join(Conversation, Conversation.project_id == Project.id)
                .where(Conversation.id == payload.conversation_id, Conversation.user_id == user.id,
                       Project.user_id == user.id))
            if kind != "new" or scheduled_at is not None or not project or payload.tool_run_mode != "auto":
                raise HTTPException(422, "仅支持工作区自动模式或手动研究计划")
            if team:
                from app.services.tools.credentials import ToolCredentialResolver
                if not ToolCredentialResolver(self.db).is_tool_enabled_for_workspace(
                        project_id=project, tool_key="workspace.files.read"):
                    raise HTTPException(403, "工作区未启用文件读取")
        if request["payload"].get("public_query"):
            from app.services.research_scope import enabled, forbids_network
            project = self.db.scalar(select(Conversation.project_id).where(Conversation.id == payload.conversation_id,
                Conversation.user_id == user.id)) if payload.conversation_id else getattr(payload, "project_id", None)
            if not enabled(self.db, user.id, project) or forbids_network(getattr(payload, "content", "") or ""):
                raise HTTPException(409, "公开检索须在当前工作区启用并符合本次联网要求。")
        if schedule_id:
            linked = self.db.scalar(select(PersonalTask).join(Conversation,
                Conversation.id == PersonalTask.conversation_id).where(PersonalTask.id == schedule_id,
                PersonalTask.scheduler == "workspace", PersonalTask.user_id == user.id, PersonalTask.status == "active",
                Conversation.user_id == user.id, Conversation.id == payload.conversation_id,
                PersonalTask.project_id.is_not_distinct_from(Conversation.project_id)))
            if not linked:
                raise HTTPException(404, "计划会话不存在")
            if linked.delivery == "followup":
                from app.services.schedule_service import followup_enabled
                if not followup_enabled():
                    raise HTTPException(409, "持续跟进未开启")
                if parallel or (scheduled_at is not None and linked.schedule == "manual"):
                    raise HTTPException(422, "持续跟进不支持并行分析或未授权的定时触发")
            if parallel and (len(linked.file_ids) < 2 or not linked.public_query and linked.delivery == "conversation"):
                raise HTTPException(422, "并行分析需要选择至少两份计划资料")
        elif payload.conversation_id:
            from app.services.schedule_service import require_interactive
            require_interactive(self.db, payload.conversation_id, uid=user.id)
        if payload.conversation_id and self.db.scalar(select(ChatRun.id).where(
                ChatRun.user_id == user.id, ChatRun.conversation_id == payload.conversation_id,
                ChatRun.status.in_(ACTIVE)).limit(1)):
            raise HTTPException(409, "请先等待当前会话的回答结束")
        total, backgrounds = self.db.execute(select(func.count(), func.count().filter(
            ChatRun.execution_mode == "background")).select_from(ChatRun).where(
            ChatRun.user_id == user.id, ChatRun.status.in_(ACTIVE))).one()
        limit = settings.user_chat_concurrency
        if total >= limit or (mode == "background" and backgrounds >= max(1, limit - 1)):
            raise exhausted("当前账号后台回答已达上限，请等待或停止已有任务")
        try:
            if kind == "new":
                turn = service.turn_bootstrapper._bootstrap_new_turn_uncommitted(
                    payload=payload, default_settings=defaults)
                conversation, user_message, assistant = turn.conversation, turn.user_message, turn.assistant_message
            else:
                conversation = service.conversation_repo.get_by_user(payload.conversation_id, user.id)
                if not conversation:
                    raise HTTPException(404, "会话不存在")
                service.message_repo.lock_conversation(conversation.id)
                rows = service.message_repo.list_for_context(conversation)
                assistant = rows[-1] if rows else None
                if not assistant or assistant.role != "assistant" or assistant.id != payload.assistant_message_id:
                    raise HTTPException(400, "仅支持最后一轮回答")
                user_message = service.message_repo.latest_user_before(assistant)
                if not user_message or (kind == "edit" and user_message.id != payload.user_message_id):
                    raise HTTPException(400, "未找到最后一轮用户消息")
                if request["payload"].get("history_mode") == "current_turn_only":
                    previous_run = self.db.scalar(select(ChatRun).where(ChatRun.assistant_message_id == assistant.id,
                        ChatRun.generation_id == assistant.generation_id, ChatRun.user_id == user.id))
                    if (previous_run is None or not _can_answer_current_turn(previous_run)
                            or not _plain_chat(request["payload"]) or json.loads(user_message.mcp_resources_json or "[]")):
                        raise HTTPException(409, "当前轮次无法仅用本轮问题回答")
                if kind == "edit":
                    service.validate_attachment_context_inputs(payload.attachments or [])
                    service.message_service.edit_and_reset_for_regeneration(user_message=user_message,
                        assistant_message=assistant, content=payload.content, uploads=payload.attachments,
                        user_id=user.id, commit=False)
                else:
                    service.message_service.reset_assistant_for_regeneration(assistant, commit=False)
            if schedule_id:
                user_message.origin = assistant.origin = "schedule"
            self.db.flush()
            run = ChatRun(execution_mode=mode, source="schedule" if schedule_id else "chat",
                schedule_id=schedule_id, scheduled_at=scheduled_at, user_id=user.id,
                conversation_id=conversation.id, project_id=conversation.project_id,
                user_message_id=user_message.id,
                assistant_message_id=assistant.id, generation_id=assistant.generation_id,
                client_request_id=request_id, request_json=encoded, status="queued", phase="queued",
                branch_requests=0 if parallel else None, branch_tools=0 if parallel else None,
                max_output_tokens=settings.chat_run_max_output_tokens,
                queued_expires_at=utcnow() + timedelta(seconds=settings.chat_run_queue_seconds))
            self.db.add(run)
            self.db.flush()
            if team:
                team_budget.initialize(run)
            if parallel or team:
                from app.services.branch_analysis import pin_provider
                pin_provider(self.db, run)
            self._event(run, {"type": "run_status", "status": "queued", "run_id": run.id})
            if commit:
                self.db.commit()
                self.db.refresh(run)
            else:
                self.db.flush()
            return run
        except MessageGenerationConflict as exc:
            if commit:
                self.db.rollback()
            raise HTTPException(409, str(exc)) from exc
        except Exception:
            if commit:
                self.db.rollback()
            raise

    def owned(self, run_id, user_id, *, lock=False):
        query = select(ChatRun).join(Conversation, Conversation.id == ChatRun.conversation_id).where(
            ChatRun.id == run_id, ChatRun.user_id == user_id, Conversation.user_id == user_id)
        if lock:
            query = query.with_for_update(of=ChatRun)
        run = self.db.scalar(query.execution_options(populate_existing=True))
        if not run:
            raise HTTPException(404, "任务不存在")
        return run

    @staticmethod
    def snapshot(run):
        from app.services.chat_handoff import available
        team = _run_options(run).get("team_mode") is True
        board = None
        if team:
            from app.services import agent_team
            board = agent_team.public_board(run)
        return {"team_mode": team, "team_board": board, **goal_control.snapshot(run),
            "handoff_available": available(run), "id": run.id, "conversation_id": run.conversation_id,
            "execution_mode": run.execution_mode, "source": run.source, "schedule_id": run.schedule_id,
            "scheduled_at": aware(run.scheduled_at).isoformat() if run.scheduled_at else None,
            "parallel_analysis": run.branch_requests is not None,
            "progress": public_progress(run),
            "assistant_message_id": run.assistant_message_id, "user_message_id": run.user_message_id,
            "status": run.status, "phase": run.phase, "content": run.content,
            "waiting_tools": wait_metadata(run).get("events", []) if run.status == "waiting_tool" else [],
            "reasoning_content": run.reasoning_content, "external_sources": json.loads(run.sources_json),
            "context_info": json.loads(run.context_json),
            "citation_audit": json.loads(run.citation_audit_json) if run.citation_audit_json else None,
            "last_event_id": run.event_sequence, "events_pruned_through": run.events_pruned_through,
            "model_attempts": run.model_attempts, "error_code": run.error_code,
            "history_mode": _run_options(run).get("history_mode", "complete"),
            "can_answer_current_turn": _can_answer_current_turn(run),
            "created_at": run.created_at.isoformat(),
            "finished_at": run.finished_at.isoformat() if run.finished_at else None}

    def progress(self, run, *, step=None, waits=None, artifact_id=None, stats=None):
        # 投影只接收固定阶段名称、已验证的业务引用和计数。绝不复制工具参数、正文或规划轨迹。
        data = public_progress(run)
        if step:
            data["steps"] = (data["steps"] + [{"name": step, "status": "succeeded"}])[-24:]
        if waits is not None:
            data["waits"] = [{key: item[key] for key in ("kind", "id", "status")}
                             for item in waits[:24] if item["status"] != "unavailable"]
        if artifact_id and artifact_id not in data["artifact_ids"]:
            data["artifact_ids"] = (data["artifact_ids"] + [artifact_id])[-24:]
        if stats:
            usage = {key: stats["provider_" + key] for key in ("input_tokens", "output_tokens")
                     if type(stats.get("provider_" + key)) is int and stats["provider_" + key] >= 0}
            if usage:
                data["usage"] = {**usage, "estimated": False}
            else:
                estimate = stats.get("total_tokens_estimate") or stats.get("prompt_total_tokens")
                if type(estimate) is int and estimate > 0:
                    data["usage"] = {"input_tokens": estimate, "estimated": True}
        if data != public_progress(run):
            run.public_progress_json = json.dumps(data, ensure_ascii=False)
            self._event(run, {"type": "run_progress", "progress": data})

    def _event(self, run, event):
        if event.get("type") == "run_snapshot":
            event["run"]["last_event_id"] = run.event_sequence + 1
        encoded = json.dumps(event, ensure_ascii=False, default=str)
        run.event_sequence += 1
        run.event_bytes += len(encoded.encode("utf-8"))
        self.db.add(ChatRunEvent(run_id=run.id, sequence=run.event_sequence, event_json=encoded))

    def to_background(self, run_id, user_id, confirmed):
        if confirmed is not True:
            raise HTTPException(422, "后台执行须先确认")
        quota_lock(self.db, user_id)
        run = self.owned(run_id, user_id, lock=True)
        if run.status not in ("queued", "running", "waiting_tool"):
            raise HTTPException(409, "已取消或已结束的任务需要新建后续请求")
        if _run_options(run).get("question_history_project_id"):
            raise HTTPException(409, "本轮已授权补查历史问题，不能转入后台")
        if run.execution_mode != "background":
            backgrounds = self.db.scalar(select(func.count()).select_from(ChatRun).where(ChatRun.user_id == user_id,
                ChatRun.execution_mode == "background", ChatRun.status.in_(ACTIVE)))
            if backgrounds >= max(1, settings.user_chat_concurrency - 1):
                raise exhausted("当前账号后台回答已达上限，请等待或停止已有任务")
            run.execution_mode = "background"
            self._event(run, {"type": "run_mode", "execution_mode": "background"})
            self.db.commit()
        return self.snapshot(run)

    def cancel(self, run_id, user_id):
        run = self.owned(run_id, user_id, lock=True)
        if run.status not in TERMINAL and run.status != "cancel_requested":
            run.cancel_requested_at = utcnow()
            if run.branch_requests is not None:
                from app.services.branch_service import cancel_submissions
                cancel_submissions(self.db, run)
            if run.status in {"queued", "waiting_tool"}:
                self._terminal(run, "cancelled", "user_cancelled")
            else:
                run.status = "cancel_requested"
                self._event(run, {"type": "run_status", "status": run.status, "run_id": run.id})
            self.db.commit()
        return self.snapshot(run)

    def _locked_claim(self, claim, *, allow_cancel=False):
        run = self.db.scalar(select(ChatRun).where(ChatRun.id == claim.run_id).with_for_update()
                             .execution_options(populate_existing=True))
        allowed = ("running", "cancel_requested") if allow_cancel else ("running",)
        if not run or run.status not in allowed or not owns_live_lease(run, owner=claim.owner, version=claim.version):
            self.db.rollback()
            return None
        generation_id = self.db.scalar(select(Message.generation_id).where(Message.id == run.assistant_message_id))
        if generation_id != run.generation_id:
            self._terminal(run, "interrupted", "generation_superseded", write_message=False)
            self.db.commit()
            return None
        # 过期后禁止开新阶段、提交片段或继续执行工具。收口路径仍须在锁内裁决取消与超时。
        if not allow_cancel and run.deadline_at and aware(run.deadline_at) <= utcnow():
            self.db.rollback()
            return None
        return run

    def _reject_old_runtime(self, run):
        from app.services.chat_tool_runtime import VERSION
        if run.tool_runtime_version == VERSION or (not run.lease_version and not run.tool_runtime_version):
            return False
        self._terminal(run, "interrupted", "tool_runtime_changed")
        return True

    def claim_next(self, owner, execution_mode="interactive"):
        now = utcnow()
        queue = select(ChatRun).where(
            ChatRun.status == "queued", ChatRun.execution_mode == execution_mode, ChatRun.queued_expires_at > now,
            or_(ChatRun.deadline_at.is_(None), ChatRun.deadline_at > now),
        ).order_by(ChatRun.created_at, ChatRun.id).with_for_update(skip_locked=True).limit(1)
        run = self.db.scalar(queue)
        if not run:
            self.db.commit()
            return None
        quota_lock(self.db, "__chat_claim_global__")
        now = utcnow()
        from app.services.branch_service import occupancy
        slots = occupancy(self.db, now)
        running = sum(slots.values())
        if slots.get(run.user_id, 0) >= settings.user_chat_concurrency:
            blocked = [uid for uid, count in slots.items() if count >= settings.user_chat_concurrency]
            run = self.db.scalar(queue.where(ChatRun.user_id.not_in(blocked)))
        if not run or self._reject_old_runtime(run):
            self.db.commit()
            return None
        if execution_mode == "background":
            from app.services.background_slot import slot_available
            if not slot_available(self.db, now):
                self.db.commit()
                return None
        now = utcnow()
        if (running >= settings.chat_run_global_concurrency or aware(run.queued_expires_at) <= now
                or run.deadline_at and aware(run.deadline_at) <= now):
            self.db.commit()
            return None
        waiting = wait_metadata(run)
        if waiting.get("ready_at") and not waiting.get("claimed_at"):
            waiting["claimed_at"] = now.isoformat()
            waiting["resumes"] += 1
            run.agent_wait_json = json.dumps(waiting, ensure_ascii=False)
        run.lease_mode = execution_mode
        run.status, run.phase = "running", "prepare"
        run.lease_owner, run.lease_version = owner, run.lease_version + 1
        run.heartbeat_at = now
        run.lease_expires_at = now + timedelta(seconds=LEASE_SECONDS)
        # 接管不能重置任务总时长，否则每次重启都可以无限续命。
        run.deadline_at = run.deadline_at or now + timedelta(seconds=settings.chat_run_total_seconds)
        if run.lease_version == 1:
            from app.services.chat_tool_runtime import VERSION
            run.tool_runtime_version = VERSION
        self._event(run, {"type": "run_status", "status": "running", "run_id": run.id})
        claim = ChatClaim(run.id, owner, run.lease_version, aware(run.deadline_at))
        self.db.commit()
        return claim

    def park_for_tools(self, claim, wait):
        run = self._locked_claim(claim)
        if not run:
            return False
        now = utcnow()
        if not run.deadline_at or aware(run.deadline_at) <= now:
            self._terminal(run, "expired", "run_total_timeout")
            self.db.commit()
            return False
        events = wait.events
        waiting = {"round": wait.round_index, "refs": wait.refs, "events": events,
                   "parked_at": now.isoformat(), "resumes": wait_metadata(run).get("resumes", 0)}
        run.status, run.phase = "waiting_tool", "tools"
        run.queued_expires_at = now
        run.lease_owner, run.lease_expires_at = None, None
        run.agent_wait_json = json.dumps(waiting, ensure_ascii=False)
        for event in events:
            self._event(run, event)
        self._event(run, {"type": "run_status", "status": run.status, "run_id": run.id})
        if goal_control.is_goal_pause(waiting, run.id):
            goal_control.parked(self, run)
        else:
            self.resume_waiting(run, now=now, waiting=waiting)
        self.db.commit()
        return True

    def resume_waiting(self, run, *, now, waiting):
        if run.status != "waiting_tool":
            return False
        if not run.deadline_at or aware(run.deadline_at) <= now:
            self._terminal(run, "expired", "run_total_timeout")
            return True
        if self._reject_old_runtime(run):
            return True
        if goal_control.is_goal_pause(waiting, run.id):
            # 仅任务所有者能显式恢复。补偿扫描只处理取消与总超时。
            return False
        states = wait_states(self.db, run, waiting["refs"], now)
        self.progress(run, waits=states)
        if not states or not all(item["ready"] for item in states):
            # 排队截止字段在等待状态用于限频补偿，平常由业务状态变化立即唤醒。
            delay = 2 if any(item["kind"] == "branch" for item in states) else 15
            run.queued_expires_at = min(aware(run.deadline_at), now + timedelta(seconds=delay))
            return False
        waiting["ready_at"] = now.isoformat()
        run.agent_wait_json = json.dumps(waiting, ensure_ascii=False)
        self._requeue(run, "tool_wait_resolved")
        return True

    def heartbeat(self, claim):
        run = self._locked_claim(claim, allow_cancel=True)
        if not run:
            return False
        if run.status == "cancel_requested":
            self.db.rollback()
            return False
        if run.deadline_at and aware(run.deadline_at) <= utcnow():
            self.db.rollback()
            return False
        run.heartbeat_at = utcnow()
        run.lease_expires_at = utcnow() + timedelta(seconds=LEASE_SECONDS)
        self.db.commit()
        return True

    def start_generation(self, claim, *, uses_model=True, followup_repair=False):
        run = self._locked_claim(claim)
        if not run:
            return False
        # 最多两次最终生成；仅已建立恢复记录的任务可以走Worker接管路径。
        if run.model_attempts >= MAX_GENERATION_ATTEMPTS:
            self.db.rollback()
            return False
        if followup_repair:
            # 同轮修复与接管共用两次额度。首答没有发布，不能触发归档、重置或重播。
            from app.models.personal import FollowupCheck
            if (not uses_model or run.model_attempts != 1 or run.phase != "generate"
                    or run.branch_requests is not None or run.source != "schedule"
                    or self.db.get(FollowupCheck, run.id) is None
                    or run.deadline_at and aware(run.deadline_at) <= utcnow()):
                return False
            run.model_attempts += 1
            self.db.commit()
            return True
        if uses_model and _run_options(run).get("team_mode"):
            from app.services.team_budget import charge_parent
            charge_parent(run, requests=1, final=True)
        if uses_model and run.branch_requests is not None:
            from app.services.branch_service import _charge
            _charge(run, requests=1, final=True)
        if run.model_attempts:
            from app.services.chat_tool_runtime import archive_partial_generation
            archive_partial_generation(self.db, run)
            run.content, run.reasoning_content, run.sources_json = "", "", "[]"
            run.citation_audit_json = None
            self._message(run, "streaming")
            # 旧事件仍可审计；订阅者收到此快照时替换当前回答，而不是拼接两次生成。
            self._event(run, {"type": "run_snapshot", "run": self.snapshot(run), "reason": "generation_restarted"})
        run.model_attempts += 1 if uses_model else 0
        run.phase = "generate"
        self._event(run, {"type": "run_phase", "phase": "generate"})
        self.db.commit()
        return True

    def reserve_provider_retry(self, claim, reason, delay_seconds):
        """首个交互生成完全无输出时，使用接管的剩余额度，保持同一轮历史和工具结果。"""
        run = self._locked_claim(claim)
        if not run:
            return False
        if (reason not in ("empty_response", "provider_busy") or not 0 <= delay_seconds <= 10
                or run.source != "chat" or run.schedule_id or run.execution_mode != "interactive"
                or run.lease_mode != "interactive" or run.phase != "generate"
                or run.model_attempts != 1 or run.model_attempts >= MAX_GENERATION_ATTEMPTS
                or run.branch_requests is not None or _run_options(run).get("parallel_analysis") or _run_options(run).get("team_mode")
                or run.content or run.reasoning_content or run.cancel_requested_at
                or run.lease_version - wait_metadata(run).get("resumes", 0) != 1
                or not run.deadline_at or aware(run.deadline_at) <= utcnow()):
            self.db.rollback()
            return False
        run.model_attempts += 1
        self._event(run, {"type": "provider_retry", "reason": reason, "attempt": run.model_attempts,
                          "delay_seconds": delay_seconds})
        self.db.commit()
        return True

    def append(self, claim, events):
        run = self._locked_claim(claim)
        if not run:
            return False
        answer, reasoning = [], []
        for event in events:
            kind = event.get("type")
            if kind == "answer_delta":
                answer.append(str(event.get("text") or ""))
            elif kind == "reasoning_delta":
                reasoning.append(str(event.get("text") or ""))
            elif kind == "context_info":
                run.context_json = json.dumps(event.get("info") or {}, ensure_ascii=False, default=str)
            elif kind == "run_phase" and event.get("phase") == "review":
                run.phase = "review"
            elif kind == "tool_sources":
                run.sources_json = json.dumps(event.get("sources") or [], ensure_ascii=False, default=str)
            self._event(run, event)
        if answer:
            run.content += "".join(answer)
        if reasoning:
            run.reasoning_content += "".join(reasoning)
        if len(run.content) + len(run.reasoning_content) > settings.chat_run_max_chars or run.event_bytes > settings.chat_run_event_max_bytes:
            self.db.rollback()
            raise ChatRunOutputBudgetExceeded("chat_output_budget_exhausted")
        if answer or reasoning or any(event.get("type") == "tool_sources" for event in events):
            self._message(run, "streaming", checkpoint=True)
        self.db.commit()
        return True

    def finish(self, claim, *, status, content=None, reasoning=None, sources=None, audit=None,
               error_code=None, metric=None, schedule_evidence=None, followup=None, knowledge_review=None, question_history=None):
        run = self._locked_claim(claim, allow_cancel=True)
        if not run:
            return False
        # 锁先观察到取消，完成也必须收口为cancelled；完成先提交则取消只读返回。
        if run.status == "cancel_requested":
            status, error_code = "cancelled", "user_cancelled"
        elif run.deadline_at and aware(run.deadline_at) <= utcnow():
            status, error_code = "expired", "run_total_timeout"
        if status in {"cancelled", "expired"}:
            # 只保留已落库的片段。仍按实际终态记录模型用量。
            content = reasoning = sources = audit = None
        if error_code == "output_budget_exhausted":
            # append 超限时回滚整批，不能再从 Worker 的内存把该批写到历史快照。
            content = reasoning = audit = None
        if followup is not None:
            if (run.source != "schedule" or not run.schedule_id or schedule_evidence is not None
                    or any(item is not None for item in (content, reasoning, sources, audit))):
                raise ValueError("跟进结果不能混用普通回答或报告交付")
            if status == "succeeded":
                from app.services.followup_service import settle
                content = settle(self.db, run, followup)
        if (status == "succeeded" and run.model_attempts and followup is None
                and not (run.content if content is None else content).strip()):
            status, error_code = "failed", "provider_empty_response"
        source_event = None
        if question_history:
            if status == "succeeded":
                question_history.check_publication(self.db)
            else:
                content = reasoning = sources = audit = None
        if knowledge_review:
            if status == "succeeded":
                knowledge_review.check_publication(self.db, audit.get("answer_review_status"))
                source_event = {"type": "tool_sources", "sources": sources}
            else:
                content = reasoning = sources = audit = None
        answer_event = ({"type": "answer_delta", "text": content}
                        if (question_history or knowledge_review or run.phase == "review" or followup is not None) and status == "succeeded" and content else None)
        final_chars = len(run.content if content is None else content) + len(
            run.reasoning_content if reasoning is None else reasoning)
        answer_bytes = len(json.dumps(answer_event, ensure_ascii=False).encode("utf-8")) if answer_event else 0
        if source_event:
            answer_bytes += len(json.dumps(source_event, ensure_ascii=False).encode("utf-8"))
        if (final_chars > settings.chat_run_max_chars
                or run.event_bytes + answer_bytes > settings.chat_run_event_max_bytes):
            if (followup is not None or knowledge_review) and status == "succeeded":
                self.db.rollback()
                raise ChatRunOutputBudgetExceeded()
            # 保留已提交片段，超限的正式正文和对应审核结果都不进入快照或 SSE。
            if status not in {"expired", "cancelled"}:
                status, error_code = "failed", "output_budget_exhausted"
            content = reasoning = audit = answer_event = None
        if source_event:
            self._event(run, source_event)
        if answer_event:
            self._event(run, answer_event)
        if content is not None:
            run.content = content
        if reasoning is not None:
            run.reasoning_content = reasoning
        if sources is not None:
            run.sources_json = json.dumps(sources, ensure_ascii=False)
        if audit is not None:
            run.citation_audit_json = json.dumps(audit, ensure_ascii=False)
            self._event(run, {"type": "citation_audit", "audit": audit})
        if metric:
            self.progress(run, stats=metric["stats"], step="生成回答" if status == "succeeded" else None)
        if status == "failed" and run.schedule_id and error_code in {"tool_state_unavailable", "schedule_scope_changed"}:
            from app.services.schedule_research import scope_issue
            run.content = scope_issue(self.db, run)
            run.sources_json = "[]"
        if status == "succeeded" and run.schedule_id and schedule_evidence:
            from app.services.schedule_delivery import finish_report
            # 仍持有租约行锁。附件、审批、授权次数、修订和终态共同提交。
            run.status = status
            self.db.flush()
            artifact_id, stage = finish_report(self.db, run, schedule_evidence)
            self.progress(run, step=stage, artifact_id=artifact_id)
        self._terminal(run, status, error_code)
        if (followup is not None or knowledge_review) and status == "succeeded" and run.event_bytes > settings.chat_run_event_max_bytes:
            # 进度和终态也占事件预算。回滚本轮建议后由 Worker 单独结算为失败。
            self.db.rollback()
            raise ChatRunOutputBudgetExceeded()
        if status == "succeeded" and run.source != "schedule":
            scope = self.db.execute(select(Conversation.project_id, UserSetting.memory_enabled,
                UserSetting.memory_auto_candidate_enabled).outerjoin(UserSetting, UserSetting.user_id == run.user_id)
                .where(Conversation.id == run.conversation_id)).one()
            self.db.add(ChatRunMemoryTrigger(run_id=run.id, available_at=utcnow(), project_id=scope.project_id,
                memory_enabled=scope.memory_enabled is not False, automatic_enabled=bool(scope.memory_auto_candidate_enabled)))
        if metric:
            row = self.db.scalar(select(ChatRuntimeMetric).where(ChatRuntimeMetric.assistant_message_id == run.assistant_message_id))
            if not row:
                row = ChatRuntimeMetric(user_id=run.user_id, conversation_id=run.conversation_id,
                    assistant_message_id=run.assistant_message_id, provider_type=metric["provider_type"],
                    model_name=metric["model_name"], status=self._message_status(status))
                self.db.add(row)
            row.provider_type, row.model_name = metric["provider_type"], metric["model_name"]
            row.status, row.stats_json = self._message_status(status), json.dumps(metric["stats"], ensure_ascii=False, default=str)
        self.db.commit()
        from app.services.agent_plugins import record_finish
        record_finish(status)
        return True

    @staticmethod
    def _message_status(status):
        return "done" if status == "succeeded" else "cancelled" if status == "cancelled" else "failed"

    def _message(self, run, status, *, checkpoint=False):
        now = utcnow()
        stmt = update(Message).where(Message.id == run.assistant_message_id,
                                    Message.generation_id == run.generation_id)
        if checkpoint:
            # 就地复制已落库的快照，正文只传给数据库一次。历史消息每秒最多同步一次。
            self.db.flush()
            stmt = stmt.where(Message.updated_at <= now - timedelta(seconds=1),
                              ChatRun.assistant_message_id == Message.id, ChatRun.id == run.id)
            values = dict(content=ChatRun.content, reasoning_content=func.nullif(ChatRun.reasoning_content, ""),
                external_sources=ChatRun.sources_json, citation_audit=ChatRun.citation_audit_json)
        else:
            values = dict(content=run.content, reasoning_content=run.reasoning_content or None,
                external_sources=run.sources_json, citation_audit=run.citation_audit_json,
                history_mode=_run_options(run).get("history_mode", "complete"))
        self.db.execute(stmt.values(**values, status=status, updated_at=now)
            .execution_options(synchronize_session=False))

    def _terminal(self, run, status, error_code, *, write_message=True):
        run.status, run.phase, run.error_code = status, "terminal", error_code
        run.finished_at, run.lease_owner, run.lease_expires_at = utcnow(), None, None
        from app.services.chat_tool_runtime import close_tool_run
        close_tool_run(self.db, run, status)
        goal_control.close(self, run)
        if _run_options(run).get("team_mode"):
            from app.services.agent_team import close_board
            if board := close_board(run, status):
                self._event(run, {"type": "team_board", "team_board": board})
        if run.branch_requests is not None:
            from app.services.branch_service import cancel_children
            cancel_children(self.db, run, status)
        if write_message:
            self._message(run, self._message_status(status))
        if status not in {"succeeded", "cancelled"}:
            summary_errors = {
                "context_summary_rebuilding": "较早对话正在后台恢复摘要，本轮尚未生成回答。请稍后重新生成。",
                "context_summary_rebuild_failed": "历史摘要恢复失败，本轮未使用不完整历史回答。请重试摘要恢复，或检查模型设置。",
            }
            public_errors = {**summary_errors, **PROVIDER_ERRORS,
                "team_budget_exhausted": "本次自主协作已达到共享请求、工具或时间上限。",
                "branch_budget_exhausted": "本次并行分析已达到请求、工具或时间上限。",
                "memory_scope_changed": "长期记忆已变化，请重试本轮回答。",
                "knowledge_scope_changed": "知识库权限或片段已变化，请重新核对资料后重试。",
                "schedule_scope_changed": "计划资料或范围已变化，请重新核对计划。",
                ContextBudgetExceeded.code: ContextBudgetExceeded.public_message,
                "tool_runtime_changed": "工具运行版本已变更，旧执行已中断，请核对原有成果后重新发起。",
                "tool_state_unavailable": "工具执行状态无法安全恢复，请重新发起任务。",
                "output_budget_exhausted": "回答超过本次任务的保存上限，请缩小回答范围后重试。",
                "output_token_limit": "模型达到本次输出 Token 上限，可查看已发布的部分正文。",
                "answer_review_budget_exhausted": "回答超出可审核范围，本轮未发布未经核实的正文。",
            }
            self._event(run, {"type": "model_error", "status": status, "error_code": error_code,
                "error": public_errors.get(error_code, "回答生成已中断，已保留收到的内容。可查看详情或重新生成。"),
                "retryable": error_code in summary_errors,
                "can_answer_current_turn": _can_answer_current_turn(run),
                "assistant_message_id": run.assistant_message_id})
        # 原生订阅收到终态即关闭；先发送具体错误，不能让终态吞掉错误说明。
        self._event(run, {"type": "run_status", "status": status, "run_id": run.id, "error_code": error_code})
        if status == "succeeded":
            self._event(run, {"type": "done", "assistant_message_id": run.assistant_message_id})

    def reconcile(self):
        now = utcnow()
        runs = list(self.db.scalars(select(ChatRun).where(or_(
            (ChatRun.status == "queued") & (ChatRun.queued_expires_at <= now),
            ChatRun.status.in_(("running", "cancel_requested")) & (ChatRun.lease_expires_at <= now),
            ChatRun.status.in_(("queued", "running", "cancel_requested")) & (ChatRun.deadline_at <= now),
        )).with_for_update(skip_locked=True).limit(100)))
        for run in runs:
            if run.status == "cancel_requested":
                self._terminal(run, "cancelled", "user_cancelled")
            elif run.deadline_at and aware(run.deadline_at) <= now:
                self._terminal(run, "expired", "run_total_timeout")
            elif run.status == "queued":
                self._terminal(run, "expired", "queue_timeout")
            elif self._reject_old_runtime(run):
                continue
            elif self._can_recover(run):
                self._requeue(run, "worker_lease_expired")
            else:
                self._terminal(run, "interrupted", "worker_lease_expired")
        waiting = self.db.scalars(select(ChatRun).where(ChatRun.status == "waiting_tool",
            or_(ChatRun.queued_expires_at <= now, ChatRun.deadline_at <= now))
            .order_by(ChatRun.queued_expires_at).with_for_update(skip_locked=True).limit(100)).all()
        resumed = sum(self.resume_waiting(run, now=now, waiting=wait_metadata(run)) for run in waiting)
        self.db.commit()
        return len(runs) + resumed

    def _can_recover(self, run):
        from app.services.chat_tool_runtime import VERSION
        if (run.tool_runtime_version != VERSION
                or run.model_attempts >= MAX_GENERATION_ATTEMPTS
                or not run.deadline_at or aware(run.deadline_at) <= utcnow()):
            return False
        message = self.db.get(Message, run.assistant_message_id, populate_existing=True)
        if not message or message.generation_id != run.generation_id:
            return False
        attempts = run.lease_version - wait_metadata(run).get("resumes", 0)
        if _run_options(run).get("tool_run_mode") != "auto":
            return attempts < MAX_WORKER_ATTEMPTS
        from app.services.planning_recovery import stalled_attempts
        return stalled_attempts(self.db, run, attempts) < settings.chat_run_auto_stall_attempts

    def _requeue(self, run, reason):
        run.status, run.phase, run.error_code = "queued", "recovering", None
        run.lease_owner, run.lease_expires_at = None, None
        run.queued_expires_at = min(aware(run.deadline_at), utcnow() + timedelta(seconds=settings.chat_run_queue_seconds))
        self._event(run, {"type": "run_status", "status": "queued", "run_id": run.id,
            "reason": reason, "recovery_attempt": run.lease_version})

    def interrupt(self, claim, *, content=None, reasoning=None, error_code="worker_interrupted"):
        run = self._locked_claim(claim, allow_cancel=True)
        if not run:
            return False
        if run.status == "cancel_requested":
            self._terminal(run, "cancelled", "user_cancelled")
        elif run.deadline_at and aware(run.deadline_at) <= utcnow():
            self._terminal(run, "expired", "run_total_timeout")
        elif self._reject_old_runtime(run):
            self.db.commit()
            return True
        elif self._can_recover(run):
            final_content = run.content if content is None else content
            final_reasoning = run.reasoning_content if reasoning is None else reasoning
            if len(final_content) + len(final_reasoning) <= settings.chat_run_max_chars:
                run.content, run.reasoning_content = final_content, final_reasoning
            self._message(run, "streaming")
            self._requeue(run, error_code)
        else:
            self._terminal(run, "interrupted", error_code)
        status = run.status
        self.db.commit()
        from app.services.agent_plugins import record_status
        record_status({"cancelled": "cancelled", "expired": "expired"}.get(status, "interrupted"))
        return True

    def prune_events(self):
        cutoff = utcnow() - timedelta(days=settings.chat_run_event_retention_days)
        runs = list(self.db.scalars(select(ChatRun).where(ChatRun.status.in_(TERMINAL),
            ChatRun.finished_at < cutoff, ChatRun.events_pruned_through < ChatRun.event_sequence)
            .with_for_update(skip_locked=True).limit(100)))
        for run in runs:
            self.db.execute(delete(ChatRunEvent).where(ChatRunEvent.run_id == run.id))
            run.events_pruned_through = run.event_sequence
        self.db.commit()
        return len(runs)
