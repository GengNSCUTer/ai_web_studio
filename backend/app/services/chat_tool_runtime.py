"""聊天工具账本统一受 ChatRun 的租约和生成版本约束。"""

import asyncio
from contextvars import ContextVar
from dataclasses import replace
from datetime import datetime, timedelta
import json
import time

from sqlalchemy import func, select

from app.models.agent_runtime import AgentApproval, AgentArtifact, AgentStep, FileRevision
from app.models.conversation import Conversation
from app.models.project import Project
from app.models.project_file import ProjectFile
from app.models.message import Message
from app.services.chat_agent_wait import wait_metadata, wait_states
from app.services.chat_run_service import ChatLeaseLost, ChatRunService
from app.services.runtime_lease import aware, utcnow
from app.services.tools import runtime_codec as codec
from app.services.tools.business_receipt import current_business_invocation, restore_business_receipt
from app.services.tools.quality import is_usable_tool_result
from app.services.tools.schemas import tool_execution_snapshot, redact_sensitive_arguments, ExternalSource, ToolTraceEvent
from app.services.tool_invocation_runtime import (
    InvocationOutcome, InvocationRuntimeError, ToolInvocationRuntime, current_invocation_runtime,
)
from app.services.chat_tool_state import CHANNEL_FIELDS, LOOP_FIELDS, restore_channels
from app.services.workspace_file_provenance import content_hash


current_tool_persistence = current_invocation_runtime
_task_artifact = ContextVar("chat_tool_task_artifact", default=None)
MAX_INVOCATIONS = 128
VERSION = "langgraph_chat_tools_v3"
CHECKPOINT_SCHEMA = 3


class ChatToolStateUnavailable(ValueError):
    """没有可安全继续执行的工具状态。"""


class ChatToolPersistence:
    def __init__(self, sessions, claim):
        self.sessions, self.claim = sessions, claim
        self.round_index = 0
        self.policy = self.skill = None
        self.wall_deadline = None
        # 同一Run的短写入排队；网络调用仍并行。SQLite测试也不依赖无效的FOR UPDATE。
        self.write_lock = asyncio.Lock()
        self.storage_failed = False

    def _lock(self, db):
        chat = ChatRunService(db)._locked_claim(self.claim)
        if (chat is None or chat.tool_runtime_version != VERSION
                or (chat.deadline_at and aware(chat.deadline_at) <= utcnow())):
            raise ChatLeaseLost()
        conversation = db.get(Conversation, chat.conversation_id, populate_existing=True)
        if not conversation or (conversation.user_id, conversation.project_id) != (chat.user_id, chat.project_id):
            raise ChatLeaseLost()
        if chat.project_id:
            project = db.get(Project, chat.project_id, populate_existing=True)
            if not project or project.user_id != chat.user_id:
                raise ChatLeaseLost()
        source = db.get(Message, chat.user_message_id, populate_existing=True)
        request = json.loads(chat.request_json)["payload"]
        if (not source or source.conversation_id != chat.conversation_id or source.role != "user"
                or ("content" in request and source.content != request["content"])):
            raise ChatToolStateUnavailable("原始用户问题已变化，不能把旧计划用于新任务")
        return chat

    def verify(self):
        with self.sessions() as db:
            self._lock(db)

    def restore(self, run, *, snapshot=None, next_node="reserve"):
        """仅从原生图载荷恢复控制状态。"""
        self.policy = run.service.run_policy.to_public_dict()
        self.skill = run.skill_context.to_public_dict() if run.skill_context else None
        with self.sessions() as db:
            chat = self._lock(db)
            if snapshot is None:
                if run.adaptive:
                    run.agent_state["planning_tokens"] = json.loads(chat.tool_progress_json or "{}").get("planning_tokens", 0)
                if chat.tool_finished_at is not None or db.scalar(select(AgentStep.id).where(
                        AgentStep.chat_run_id == chat.id).limit(1)) is not None:
                    raise ValueError("工具运行缺少恢复数据，不能重新规划旧任务")
                return "reserve"
            if not isinstance(snapshot, dict) or snapshot.get("checkpoint_schema") != CHECKPOINT_SCHEMA:
                raise ValueError("不支持的工具检查点版本")
            saved = restore_channels(snapshot)
            if saved["version"] != VERSION or saved["policy"] != self.policy or saved["skill"] != self.skill:
                raise ValueError("工具运行版本、Skill或预算已变化，不能继续旧计划")
            if saved.get("parameters_redacted") and next_node == "execute":
                raise ValueError("调用参数包含已脱敏内容，不能用脱敏值恢复执行")
            if run.adaptive:
                if not isinstance(saved.get("agent_state"), dict):
                    raise ValueError("自适应循环缺少恢复状态")
                run.agent_state = saved["agent_state"]
                run.agent_state["planning_tokens"] = max(run.agent_state["planning_tokens"],
                    json.loads(chat.tool_progress_json or "{}").get("planning_tokens", 0))
            for name in LOOP_FIELDS:
                setattr(run, name, saved["loop"][name])
            artifacts = {}
            run.sources = self._restore_evidence(db, chat, run.sources, artifacts)
            run.used_call_ids = set(saved["used_call_ids"])
            run.call_ledger._blockers_by_fingerprint = saved["blockers"]
            if saved.get("plan") is not None:
                run.plan = saved["plan"]
            for name in ("planning_rounds_used", "tool_calls_used", "replans_used"):
                setattr(run.budget, name, saved["budget"][name])
            run.budget.tool_calls_used = max(run.budget.tool_calls_used, self._attempts(db, chat.id))
            # 持久化绝对截止时间；进程退出和排队等待都不能给工具阶段补回预算。
            self.wall_deadline = datetime.fromisoformat(saved["wall_deadline"])
            remaining = (aware(self.wall_deadline) - utcnow()).total_seconds()
            run.budget.started_at = time.perf_counter() - run.budget.policy.max_wall_clock_seconds + remaining
            self.round_index = run.round_index
            if run.adaptive or next_node == "wait":
                self._mark_stale_sources(db, chat, run.sources)
            else:
                self._validate_sources(db, chat, [source for source in run.sources
                    if not source.metadata.get("agent_evidence_stale")])
            run.service.executor.action_guard.remember_sources(run.sources)
            self._validate_plan(db, run.service.executor, getattr(run, "plan", None), saved.get("tool_snapshots", {}))
            # 先前轮次已完成也必须按当前权限复核，不能只检查最后一轮。
            from app.services.tools.catalog import ToolCatalog
            from app.services.tools.credentials import ToolCredentialResolver
            from app.services.tools.schemas import PlannedToolCall
            catalog = ToolCatalog(db=db, user_id=run.service.executor.user_id, project_id=run.service.executor.project_id)
            resolver = ToolCredentialResolver(db)
            for step in db.scalars(select(AgentStep).where(AgentStep.chat_run_id == chat.id, AgentStep.sequence > 0)):
                state = json.loads(step.result_json or "{}")
                if step.attempts == 0 and not state.get("artifact_id"):
                    continue
                definition = catalog.get_or_none(step.tool_key)
                call = PlannedToolCall(step.call_id, step.tool_key, "", "", step.tool_key, 1, "",
                    arguments=json.loads(step.arguments_json))
                if not definition or state.get("tool_snapshot") != tool_execution_snapshot(definition) or not self._reuse_allowed(
                        db, run.service.executor, resolver, definition, call):
                    raise ValueError("已有工具结果的当前权限、版本或文件范围已变化")
                artifact_id = state.get("artifact_id")
                artifact = db.get(AgentArtifact, artifact_id) if artifact_id else None
                if artifact_id and artifact is None:
                    raise ValueError("已提交工具产物缺失，不能继续旧任务")
                if artifact:
                    if artifact.id not in artifacts:
                        self._verify_result_artifact(chat, step, artifact)
                if artifact and next_node == "execute" and remaining <= 0:
                    response = artifacts.get(artifact.id)
                    if response is None:
                        response, _ = codec.loads(artifact.content_json)
                    self._link_evidence(artifact.id, response.sources)
                    if run.adaptive:
                        self._mark_stale_sources(db, chat, response.sources)
                        response.sources = [source for source in response.sources if not source.metadata.get("agent_evidence_stale")]
                    else:
                        self._validate_sources(db, chat, response.sources)
                    if is_usable_tool_result(response):
                        # 工具截止时间可能在Worker离线时耗尽；已提交有效证据仍可用于部分回答。
                        run.service._merge_sources(run.sources, response.sources)
                        run.service.executor.action_guard.remember_sources(response.sources)
            return next_node

    @staticmethod
    def _attempts(db, chat_id):
        return db.scalar(select(func.coalesce(func.sum(AgentStep.attempts), 0)).where(
            AgentStep.chat_run_id == chat_id, AgentStep.sequence > 0)) or 0

    def attempts_used(self):
        with self.sessions() as db:
            chat = self._lock(db)
            return self._attempts(db, chat.id)

    @classmethod
    def _mark_stale_sources(cls, db, chat, sources):
        for source in sources:
            try:
                cls._validate_sources(db, chat, [source], check_revision=True)
            except ValueError:
                source.metadata["agent_evidence_stale"] = True
                source.used_in_prompt = False

    def wait_result(self, round_index, refs):
        with self.sessions() as db:
            chat = self._lock(db)
            waiting = wait_metadata(chat)
            if waiting.get("round") != round_index or waiting.get("refs") != refs or not waiting.get("claimed_at"):
                return None
            states = wait_states(db, chat, refs, utcnow())
            from app.services.tools.schemas import PlannedToolCall
            sources = []
            for state in states:
                if state["kind"] != "approval" or state["status"] != "consumed":
                    continue
                step = db.scalar(select(AgentStep).where(AgentStep.chat_run_id == chat.id,
                    AgentStep.call_id == f"{round_index}:{state['call_id']}"))
                if not step:
                    continue
                receipt = json.loads(step.result_json).get("business_receipt")
                if receipt != {"kind": "file_edit", "id": state["id"]}:
                    continue
                call = PlannedToolCall(state["call_id"], step.tool_key, "workspace", "workspace_file", step.tool_key,
                    1, "", arguments=json.loads(step.arguments_json))
                restored = restore_business_receipt(db, chat, call, receipt)
                if restored and restored[0].status == "success":
                    sources.extend(restored[0].sources)
            delay = datetime.fromisoformat(waiting["claimed_at"]) - datetime.fromisoformat(waiting["parked_at"])
            return states, sources, delay

    def record_agent_progress(self, run, stage):
        with self.sessions() as db:
            chat = self._lock(db)
            state = json.loads(chat.tool_progress_json or "{}")
            marker = [run.round_index, stage]
            if marker in state.get("progress_markers", []):
                return
            state.setdefault("progress_markers", []).append(marker)
            chat.tool_progress_json = json.dumps(state)
            ChatRunService(db)._event(chat, {"type": "tool_agent_progress",
                "stage": stage, "round": run.round_index, "action": getattr(run.plan, "agent_action", None),
                "tool_calls": run.budget.tool_calls_used, "observed_sources": len(run.sources),
                "compactions": run.agent_state["compactions"]})
            db.commit()

    def reserve_planning_tokens(self, tokens, maximum):
        with self.sessions() as db:
            chat = self._lock(db)
            state = json.loads(chat.tool_progress_json or "{}")
            total = state.get("planning_tokens", 0) + tokens
            if total > maximum:
                return None
            state["planning_tokens"] = total
            chat.tool_progress_json = json.dumps(state)
            db.commit()
            return total

    def checkpoint_state(self, run):
        """构造图节点的结构化输出。LangGraph 按通道处理版本和序列化。"""
        if self.storage_failed:
            # 持久化失败不能被Workflow误当成普通工具故障后继续规划副作用操作。
            raise ChatLeaseLost()
        self.wall_deadline = self.wall_deadline or utcnow() + timedelta(milliseconds=run.budget.remaining_wall_clock_ms)
        plan = getattr(run, "plan", None)
        snapshots = {call.tool_key: tool_execution_snapshot(run.service.registry.get(call.tool_key))
                     for call in plan.calls if run.service.registry.get_or_none(call.tool_key)} if plan else {}
        saved = {"version": VERSION, "policy": self.policy, "skill": self.skill,
            "loop": {name: getattr(run, name) for name in LOOP_FIELDS}, "used_call_ids": sorted(run.used_call_ids),
            "plan": plan,
            "blockers": run.call_ledger._blockers_by_fingerprint,
            "budget": {name: getattr(run.budget, name) for name in ("planning_rounds_used", "tool_calls_used", "replans_used")},
            "wall_deadline": self.wall_deadline.isoformat(), "tool_snapshots": snapshots}
        # 凭据形状的调用参数不能在脱敏后被当成原始参数重放。
        saved["parameters_redacted"] = any(redact_sensitive_arguments(call.arguments) != call.arguments for call in plan.calls) if plan else False
        fields = saved | saved["loop"]
        fields["sources"] = self._checkpoint_evidence(run.sources)
        state = {channel: {name: fields[name] for name in names} for channel, names in CHANNEL_FIELDS.items()}
        if run.adaptive:
            state["progress_state"]["agent_state"] = run.agent_state
        self.round_index = run.round_index
        return {"checkpoint_schema": CHECKPOINT_SCHEMA, **codec.sanitize(state)}

    def finish(self):
        """提交业务终态。重跑图的收尾节点时保留第一次提交的时间。"""
        with self.sessions() as db:
            chat = self._lock(db)
            if chat.tool_finished_at is not None:
                return
            chat.tool_finished_at = utcnow()
            for step in db.scalars(select(AgentStep).where(AgentStep.chat_run_id == chat.id,
                    AgentStep.sequence > 0, AgentStep.status == "running")):
                step.status, step.error_code = "blocked", "recovery_outcome_unknown"
                step.finished_at, step.lease_owner, step.lease_expires_at = utcnow(), None, None
            db.commit()

    def _validate_plan(self, db, executor, plan, snapshots):
        from app.services.tools.catalog import ToolCatalog
        from app.services.tools.credentials import ToolCredentialResolver
        catalog = ToolCatalog(db=db, user_id=executor.user_id, project_id=executor.project_id)
        resolver = ToolCredentialResolver(db)
        if not plan:
            return
        for call in plan.calls:
            definition = catalog.get_or_none(call.tool_key)
            if not definition:
                raise ValueError("工具定义发生变化，不能恢复旧调用")
            ToolInvocationRuntime.verify_snapshot(definition, snapshots.get(call.tool_key))
            if not definition.enabled_by_default or not resolver.is_tool_enabled_for_workspace(
                    project_id=executor.project_id, tool_key=call.tool_key):
                raise ValueError("工具已禁用，不能复用旧结果")
            if self.skill and call.tool_key not in self.skill["allowed_tool_keys"]:
                raise ValueError("工具已不在当前Skill权限内")

    async def checkpoint_reply(self, execute, call):
        """原生 Task 保存业务产物引用；未提交业务产物的结果直接入图。"""
        token = _task_artifact.set(None)
        try:
            response, events = await execute(call)
            artifact_id = _task_artifact.get()
        finally:
            _task_artifact.reset(token)
        reply = {"artifact_id": artifact_id} if artifact_id else {"response": response}
        # 正式结果事件已随产物提交。检查点只另记本次复用的事件。
        if artifact_id:
            events = [event for event in events if event.type == "tool_result_reused"]
        return codec.sanitize({**reply, "events": events})

    @staticmethod
    def _verify_result_artifact(chat, step, artifact):
        if artifact.artifact_type != "chat_tool_result":
            raise ChatToolStateUnavailable("工具结果引用了错误的产物类型")
        ToolInvocationRuntime.validate_artifact(chat, step, artifact)
        ToolInvocationRuntime.verify_artifact_content(artifact)

    @staticmethod
    def _link_evidence(artifact_id, sources):
        for index, source in enumerate(sources):
            source._checkpoint_ref = (artifact_id, index)

    @staticmethod
    def _checkpoint_evidence(sources):
        return [source if source._checkpoint_ref is None else {
            "ref": source._checkpoint_ref, "used_in_prompt": source.used_in_prompt,
            "stale": source.metadata.get("agent_evidence_stale", False),
        } for source in sources]

    @classmethod
    def _restore_evidence(cls, db, chat, saved, artifacts):
        sources = []
        for entry in saved:
            if isinstance(entry, ExternalSource):
                sources.append(entry)
                continue
            artifact_id, index = entry["ref"]
            if artifact_id not in artifacts:
                artifact = db.get(AgentArtifact, artifact_id)
                step = db.get(AgentStep, artifact.step_id) if artifact and artifact.step_id else None
                if (not step or not artifact or step.chat_run_id != chat.id
                        or json.loads(step.result_json or "{}").get("artifact_id") != artifact.id):
                    raise ChatToolStateUnavailable("工具证据缺少已提交的产物")
                cls._verify_result_artifact(chat, step, artifact)
                artifacts[artifact_id], _ = codec.loads(artifact.content_json)
            available = artifacts[artifact_id].sources
            if type(index) is not int or not 0 <= index < len(available):
                raise ChatToolStateUnavailable("工具证据引用超出产物范围")
            source = replace(available[index], metadata=dict(available[index].metadata),
                used_in_prompt=entry["used_in_prompt"], _checkpoint_ref=(artifact_id, index))
            if entry["stale"]:
                source.metadata["agent_evidence_stale"] = True
            sources.append(source)
        return sources

    def read_checkpoint_reply(self, executor, call, reply):
        """读取已提交结果并复核当前授权；这里没有执行器或外部调用。"""
        with self.sessions() as db:
            chat = self._lock(db)
            events = reply["events"]
            if "artifact_id" in reply:
                from app.services.tools.catalog import ToolCatalog
                from app.services.tools.credentials import ToolCredentialResolver

                step = db.scalar(select(AgentStep).where(AgentStep.chat_run_id == chat.id,
                    AgentStep.call_id == f"{self.round_index}:{call.call_id}"))
                artifact = db.get(AgentArtifact, reply["artifact_id"])
                state = json.loads(step.result_json or "{}") if step else {}
                if not step or not artifact or state.get("artifact_id") != artifact.id or step.tool_key != call.tool_key:
                    raise ChatToolStateUnavailable("工具任务引用的业务产物不存在或不匹配")
                definition = ToolCatalog(db=db, user_id=chat.user_id, project_id=chat.project_id).get_or_none(call.tool_key)
                if not definition or state.get("tool_snapshot") != tool_execution_snapshot(definition):
                    raise ChatToolStateUnavailable("工具任务结果的版本已变化")
                self._verify_result_artifact(chat, step, artifact)
                response, stored_events = codec.loads(artifact.content_json)
                events = [*stored_events, *events]
                if response.status in {"success", "confirmation_required"} and not self._reuse_allowed(
                        db, executor, ToolCredentialResolver(db), definition, call):
                    raise ChatToolStateUnavailable("工具任务结果的权限已变化")
                self._link_evidence(artifact.id, response.sources)
            else:
                response = reply["response"]
            # 审批提案在等待节点检查当前状态。其余结果须在依赖和结果绑定前确认来源仍有效。
            if response.status != "confirmation_required" and response.result_semantics != "approval_draft":
                auto = bool(self.policy and self.policy["mode"] == "auto")
                try:
                    self._validate_sources(db, chat, response.sources, check_revision=auto)
                except ValueError:
                    if not auto:
                        raise
                    return executor._skipped(call, "旧结果引用的资料版本已改变，请重新读取当前资料。")
            return response, events

    async def execute(self, executor, call, execute):
        """逐调用先保存意图、后原子提交结果；并行分支各自使用独立短Session。"""
        from app.services.tools.db_boundary import release_read_transaction
        release_read_transaction(executor.db)
        try:
            async with self.write_lock:
                decision = await asyncio.to_thread(self._begin_call, executor, call)
        except Exception:
            self.storage_failed = True
            raise ChatLeaseLost() from None
        if decision[0] == "reused":
            result, events = decision[1]
            if len(decision) > 3:
                _task_artifact.set(decision[3])
            executor.action_guard.remember_sources(result.sources)
            events.append(ToolTraceEvent(type="tool_result_reused", payload={"call_id": call.call_id,
                "tool_key": call.tool_key, "chat_run_id": self.claim.run_id, "original_result_snapshot": True,
                "reuse_kind": decision[2] if len(decision) > 2 else "recovery"}))
            return result, events
        if decision[0] == "blocked":
            return executor._skipped(call, decision[1])
        token = current_business_invocation.set((self, decision[1], call.tool_key))
        try:
            result = await execute(call)
        except (Exception, asyncio.CancelledError):
            if executor.db is not None:
                executor.db.rollback()
            raise
        finally:
            current_business_invocation.reset(token)
        try:
            async with self.write_lock:
                artifact_id = await asyncio.to_thread(self._complete_call, decision[1], result)
                _task_artifact.set(artifact_id)
        except Exception:
            self.storage_failed = True
            raise ChatLeaseLost() from None
        return result

    def lock_business_step(self, db, step_id):
        chat = self._lock(db)
        step = db.get(AgentStep, step_id, populate_existing=True)
        if (not step or step.chat_run_id != chat.id or step.status != "running"
                or step.lease_owner != self.claim.owner or step.lease_version != self.claim.version):
            raise ChatLeaseLost()
        return step

    def _begin_call(self, executor, call):
        from app.services.tools.workflow import ToolWorkflowService
        key = f"{self.round_index}:{call.call_id}"
        if len(key) > 128:
            return "blocked", "调用标识过长，无法建立可恢复步骤。"
        with self.sessions() as db:
            chat = self._lock(db)
            # 在线Catalog和凭据使用本线程独立Session重建，不能跨线程共享Executor的Session。
            from app.services.tools.catalog import ToolCatalog
            from app.services.tools.credentials import ToolCredentialResolver
            catalog = ToolCatalog(db=db, user_id=executor.user_id, project_id=executor.project_id)
            definition = catalog.get_or_none(call.tool_key)
            initial = executor.catalog.get_or_none(call.tool_key)
            if definition is None or initial is None or tool_execution_snapshot(definition) != tool_execution_snapshot(initial):
                return "blocked", "工具定义已变化或不再可用。"
            resolver = ToolCredentialResolver(db)
            if self.skill:
                from app.services.plugin_service import require_plugin_skill_scope
                from app.services.skill_catalog import SkillCatalogError
                try:
                    require_plugin_skill_scope(db, chat.user_id, chat.project_id, self.skill["skill_key"])
                except SkillCatalogError:
                    return "blocked", "Skill 的版本或项目授权已变化。"
            step = db.scalar(select(AgentStep).where(AgentStep.chat_run_id == chat.id, AgentStep.call_id == key))
            # 复用现有指纹算法；AgentStep列存64位摘要，不存展示用的sha256:前缀。
            signature = ToolWorkflowService.call_fingerprint_for(call).split(":", 1)[1]
            if step:
                state = json.loads(step.result_json or "{}")
                if (step.tool_key != call.tool_key or ((step.attempts or state.get("artifact_id")) and step.arguments_hash != signature)
                        or state.get("tool_snapshot") != tool_execution_snapshot(definition)):
                    return "blocked", "工具或参数与已保存步骤不一致。"
                if not self._reuse_allowed(db, executor, resolver, definition, call):
                    return "blocked", "当前权限、文件范围或凭据不再允许复用该结果。"
                artifact = db.get(AgentArtifact, state.get("artifact_id")) if state.get("artifact_id") else None
                if state.get("business_receipt"):
                    if artifact is not None:
                        ToolInvocationRuntime.validate_artifact(chat, step, artifact)
                        ToolInvocationRuntime.verify_artifact_content(artifact)
                    restored = restore_business_receipt(db, chat, call, state["business_receipt"])
                    if not restored:
                        return "blocked", "已有业务动作的结果需要核实。"
                    if not artifact:
                        self._store_result(db, chat, step, restored)
                        db.commit()
                    return "reused", restored, "business_receipt"
                decision = ToolInvocationRuntime.reconcile(chat, step, definition, artifact=artifact,
                    artifact_expected=bool(state.get("artifact_id")), active_owner=self.claim.owner, active_version=self.claim.version)
                if decision.action == "reuse":
                    restored = codec.loads(artifact.content_json)
                    try:
                        self._validate_sources(db, chat, restored[0].sources, check_revision=bool(self.policy and self.policy["mode"] == "auto"))
                    except ValueError:
                        if self.policy and self.policy["mode"] == "auto":
                            return "blocked", "旧结果引用的资料版本已改变，请重新读取当前资料。"
                        raise
                    return "reused", restored, "recovery", artifact.id
                if decision.action == "block":
                    return "blocked", decision.reason
            else:
                sequence = (db.scalar(select(func.max(AgentStep.sequence)).where(AgentStep.chat_run_id == chat.id)) or 0) + 1
                if sequence > MAX_INVOCATIONS:
                    return "blocked", "持久化工具步骤已达到上限。"
                step = AgentStep(chat_run_id=chat.id, sequence=sequence, call_id=key, tool_key=call.tool_key,
                    arguments_json=json.dumps(call.public_arguments(), ensure_ascii=False),
                    arguments_hash=signature, status="running", attempts=0, max_attempts=3,
                        result_json=json.dumps({"tool_snapshot": tool_execution_snapshot(definition)}))
                db.add(step)
                db.flush()
            if not definition.read_only and not step.attempts:
                blocked, restored, receipt = self._prior_business_action(db, chat, step, definition, call, signature)
                if restored:
                    state = json.loads(step.result_json or "{}")
                    state["business_receipt"] = receipt
                    step.result_json = json.dumps(state)
                    step.arguments_hash = signature
                    step.arguments_json = json.dumps(call.public_arguments(), ensure_ascii=False)
                    self._store_result(db, chat, step, restored)
                    db.commit()
                    return "reused", restored
                if blocked:
                    return "blocked", "相同业务动作已发起或目标仍待核实，请查看原回执。"
            if definition.read_only and not step.attempts and self._reuse_allowed(db, executor, resolver, definition, call):
                restored = self._reusable_read(db, chat, step, definition, call, signature)
                if restored:
                    step.arguments_hash = signature
                    step.arguments_json = json.dumps(call.public_arguments(), ensure_ascii=False)
                    artifact_id = self._store_result(db, chat, step, restored)
                    db.commit()
                    return "reused", restored, "read_within_run", artifact_id
            if self.policy and self._attempts(db, chat.id) >= self.policy["max_total_tool_calls"]:
                return "blocked", "该任务实际工具请求已达到总预算，不再发起新的调用。"
            step.arguments_hash = signature
            step.arguments_json = json.dumps(call.public_arguments(), ensure_ascii=False)
            try:
                ToolInvocationRuntime.start_attempt(chat, step, owner=self.claim.owner,
                    lease_version=self.claim.version, lease_expires_at=chat.lease_expires_at)
            except InvocationRuntimeError as exc:
                return "blocked", str(exc)
            step_id = step.id
            db.commit()
            return "execute", step_id

    @classmethod
    def _reusable_read(cls, db, chat, step, definition, call, signature):
        from app.services.agent_artifact_store import AgentArtifactStore

        if definition.risk_level != "low" or call.arguments.get("refresh") is True:
            return None
        ttl = {"workspace.files.read": 0, "agent.artifacts.read": 0, "web.tavily.search": 120,
               "web.exa.search": 120, "amap.maps.weather": 60}.get(call.tool_key)
        if ttl is None:
            return None
        previous = db.scalar(select(AgentStep).where(AgentStep.chat_run_id == chat.id,
            AgentStep.tool_key == call.tool_key, AgentStep.id != step.id, AgentStep.attempts > 0,
            AgentStep.arguments_hash == signature, AgentStep.status == "succeeded")
            .order_by(AgentStep.sequence.desc()).limit(1))
        if not previous or not previous.finished_at or (ttl and aware(previous.finished_at) + timedelta(seconds=ttl) <= utcnow()):
            return None
        saved = json.loads(previous.result_json or "{}")
        if saved.get("tool_snapshot") != tool_execution_snapshot(definition):
            return None
        artifact = db.get(AgentArtifact, saved.get("artifact_id")) if saved.get("artifact_id") else None
        if not artifact:
            return None
        try:
            ToolInvocationRuntime.validate_artifact(chat, previous, artifact)
            ToolInvocationRuntime.verify_artifact_content(artifact)
            result, _ = codec.loads(artifact.content_json)
            if not is_usable_tool_result(result):
                return None
            cls._validate_sources(db, chat, result.sources, check_revision=True)
            if call.tool_key == "agent.artifacts.read":
                original = db.get(AgentArtifact, call.arguments["artifact_id"])
                origin_run = AgentArtifactStore(db).owner(original) if original else None
                if not original or not origin_run or not AgentArtifactStore(db).reusable(origin_run, original):
                    return None
                if not all(source.metadata.get("content_hash") == original.content_hash for source in result.sources):
                    return None
        except (ValueError, KeyError, TypeError):
            return None
        # 下游绑定和引用只看到本轮调用 ID，正文和来源版本仍对应原证据。
        sources = [replace(source, metadata={**source.metadata, "call_id": call.call_id}, citation_label=None)
                   for source in result.sources]
        return replace(result, call=call, sources=sources, elapsed_ms=0), []

    @staticmethod
    def _prior_business_action(db, chat, step, definition, call, signature):
        # _lock 已锁定父任务，计划中预先登记的步骤也经过这里。版本变化不产生新的同一替换动作。
        def intent(arguments):
            return {key: value for key, value in arguments.items() if key != "expected_revision_id"}

        target = call.arguments.get("file_id")
        candidates = db.scalars(select(AgentStep).where(AgentStep.chat_run_id == chat.id,
            AgentStep.tool_key == call.tool_key, AgentStep.id != step.id, AgentStep.attempts > 0)
            .order_by(AgentStep.sequence)).all()
        for prior in candidates:
            saved = json.loads(prior.result_json or "{}")
            arguments = json.loads(prior.arguments_json)
            same = prior.arguments_hash == signature or (target and intent(arguments) == intent(call.arguments))
            if not same:
                if (target and arguments.get("file_id") == target
                        and prior.status in {"running", "waiting_approval"}):
                    return True, None, None
                continue
            if saved.get("tool_snapshot") != tool_execution_snapshot(definition):
                return True, None, None
            receipt = saved.get("business_receipt")
            return True, restore_business_receipt(db, chat, call, receipt), receipt
        return False, None, None

    _reuse_allowed = staticmethod(ToolInvocationRuntime.reuse_allowed)

    @staticmethod
    def _validate_sources(db, chat, sources, *, check_revision=False):
        checked_files = set()
        for source in sources:
            approval_id = source.metadata.get("approval_id")
            if approval_id and not source.metadata.get("applied"):
                approval = db.get(AgentApproval, approval_id, populate_existing=True)
                if not approval or approval.status != "pending" or aware(approval.expires_at) <= utcnow():
                    raise ValueError("审批状态已变化，请查看当前审批或文件版本，不复用旧等待说明")
            if source.source_type not in {"workspace_file_read", "workspace_csv_profile"} or source.provider != "workspace":
                continue
            file_id, expected_hash = source.metadata.get("file_id"), source.metadata.get("content_hash")
            if not isinstance(file_id, str) or not isinstance(expected_hash, str) or not chat.project_id:
                raise ChatToolStateUnavailable("文件证据缺少有效的来源版本")
            if (file_id, expected_hash) not in checked_files:
                item = db.scalar(select(ProjectFile).where(ProjectFile.id == file_id,
                    ProjectFile.user_id == chat.user_id, ProjectFile.project_id == chat.project_id)
                    .execution_options(populate_existing=True))
                if item is None:
                    raise ChatToolStateUnavailable("文件证据范围已变化")
                if content_hash(item.parsed_text or "") != expected_hash:
                    raise ChatToolStateUnavailable("文件证据正文已变化，不能复用旧结果")
                if check_revision:
                    latest = db.scalar(select(FileRevision.id).where(FileRevision.project_file_id == file_id)
                                       .order_by(FileRevision.revision_number.desc()).limit(1))
                    if latest != source.metadata.get("revision_id"):
                        raise ChatToolStateUnavailable("文件版本已变化，不能复用旧结果")
                checked_files.add((file_id, expected_hash))

    def _complete_call(self, step_id, result):
        with self.sessions() as db:
            chat = self._lock(db)
            step = db.get(AgentStep, step_id, populate_existing=True)
            if (not step or step.chat_run_id != chat.id or step.lease_version != self.claim.version
                    or step.lease_owner != self.claim.owner or step.status != "running"):
                raise ChatLeaseLost()
            artifact_id = self._store_result(db, chat, step, result)
            db.commit()
            return artifact_id

    @staticmethod
    def _store_result(db, chat, step, result):
        artifact = ToolInvocationRuntime.create_artifact(db, run=chat, step=step,
            artifact_type="chat_tool_result", content_json=codec.dumps(result),
            preview=f"{step.tool_key}：{result[0].status}", max_bytes=2 * 1024 * 1024)
        state = json.loads(step.result_json)
        response = result[0]
        step.status = InvocationOutcome.from_result(response).step_status
        state.update(artifact_id=artifact.id, quality_status=response.quality_status, result_status=response.status)
        step.result_json = json.dumps(state)
        step.finished_at, step.lease_owner, step.lease_expires_at = utcnow(), None, None
        return artifact.id

def archive_partial_generation(db, chat):
    """与正文重置在同一事务保存旧生成片段。"""
    from app.services.agent_artifact_store import AgentArtifactStore

    payload = codec.dumps({"attempt": chat.model_attempts, "content": chat.content,
        "reasoning_content": chat.reasoning_content, "sources": json.loads(chat.sources_json)})
    AgentArtifactStore(db).create(run=chat, step=None,
        artifact_type="chat_generation_partial", content_json=payload,
        preview=f"第{chat.model_attempts}次生成中断，保留{len(chat.content)}字符", prompt_state="archived")


def close_tool_run(db, chat, status):
    """父任务收口时关闭未完成调用，已提交产物仍可追溯。"""
    for step in db.scalars(select(AgentStep).where(AgentStep.chat_run_id == chat.id,
            AgentStep.status.in_(("planned", "running", "pending")))):
        step.status = "cancelled" if status == "cancelled" else "failed"
        step.lease_owner, step.lease_expires_at, step.finished_at = None, None, utcnow()
