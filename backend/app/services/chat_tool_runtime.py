"""Chat工具业务进度：复用Agent表，所有提交受父Chat租约和generation约束。"""

import asyncio
from dataclasses import asdict, replace
from datetime import datetime, timedelta
import json
import time

from sqlalchemy import func, select

from app.models.agent_runtime import AgentApproval, AgentArtifact, AgentRun, AgentStep, FileRevision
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
from app.services.tools.schemas import tool_execution_snapshot, redact_sensitive_arguments, ToolTraceEvent
from app.services.tool_invocation_runtime import (
    InvocationOutcome, InvocationRuntimeError, ToolInvocationRuntime, current_invocation_runtime,
)
from app.services.chat_tool_snapshot import ChatToolSnapshotCodec, LOOP_FIELDS
from app.services.workspace_file_provenance import content_hash


current_tool_persistence = current_invocation_runtime
RUNTIME = "chat_tool_workflow"
VERSION = "langgraph_chat_tools_v2"


class ChatToolStateUnavailable(ValueError):
    """没有可安全继续执行的工具状态。"""


class ChatToolPersistence:
    def __init__(self, sessions, claim):
        self.sessions, self.claim = sessions, claim
        self.agent_id = self.coordinator_id = None
        self.round_index = 0
        self.policy = self.skill = None
        self.wall_deadline = None
        # 同一Run的短写入排队；网络调用仍并行。SQLite测试也不依赖无效的FOR UPDATE。
        self.write_lock = asyncio.Lock()
        self.storage_failed = False

    @staticmethod
    def key(chat_id):
        return f"chat-tools:{chat_id}"

    def _lock(self, db):
        chat = ChatRunService(db)._locked_claim(self.claim)
        if chat is None or (chat.deadline_at and aware(chat.deadline_at) <= utcnow()):
            raise ChatLeaseLost()
        conversation = db.get(Conversation, chat.conversation_id, populate_existing=True)
        if not conversation or conversation.user_id != chat.user_id:
            raise ChatLeaseLost()
        if conversation.project_id:
            project = db.get(Project, conversation.project_id, populate_existing=True)
            if not project or project.user_id != chat.user_id:
                raise ChatLeaseLost()
        agent = db.scalar(select(AgentRun).where(AgentRun.idempotency_key == self.key(chat.id))
            .with_for_update().execution_options(populate_existing=True))
        if not agent or agent.chat_run_id != chat.id or agent.user_id != chat.user_id or agent.project_id != conversation.project_id:
            raise ChatLeaseLost()
        state = json.loads(agent.input_json)
        if state.get("runtime_engine") != VERSION or state.get("generation_id") != chat.generation_id:
            raise ChatLeaseLost()
        source = db.get(Message, chat.user_message_id, populate_existing=True)
        request = json.loads(chat.request_json)["payload"]
        if (not source or source.conversation_id != chat.conversation_id or source.role != "user"
                or ("content" in request and source.content != request["content"])):
            raise ChatToolStateUnavailable("原始用户问题已变化，不能把旧计划用于新任务")
        self.agent_id = agent.id
        return chat, agent

    def initialize(self):
        """首次领取后建立关联；旧Run没有此记录时不自动改变原恢复语义。"""
        with self.sessions() as db:
            chat = ChatRunService(db)._locked_claim(self.claim)
            if not chat:
                raise ChatLeaseLost()
            conversation = db.get(Conversation, chat.conversation_id)
            agent, coordinator = ensure_tool_run(db, chat, conversation)
            self.coordinator_id = coordinator.id
            self.agent_id = agent.id
            db.commit()
            # 重新走范围与版本检查，旧generation不能借initialize复用同名记录。
            self._lock(db)

    def restore(self, run, *, snapshot=None, next_node="reserve"):
        """仅从原生图载荷恢复控制状态。"""
        self.policy = run.service.run_policy.to_public_dict()
        self.skill = run.skill_context.to_public_dict() if run.skill_context else None
        with self.sessions() as db:
            _, agent = self._lock(db)
            if snapshot is None:
                if run.adaptive:
                    run.agent_state["planning_tokens"] = json.loads(agent.planner_state_json or "{}").get("planning_tokens", 0)
                if self._attempts(db, agent.id) or agent.status == "succeeded":
                    raise ValueError("工具运行缺少恢复数据，不能重新规划旧任务")
                return "reserve"
            saved = ChatToolSnapshotCodec(db, agent).unpack(snapshot)
            if saved["version"] != VERSION or saved["policy"] != self.policy or saved["skill"] != self.skill:
                raise ValueError("工具运行版本、Skill或预算已变化，不能继续旧计划")
            if saved.get("parameters_redacted") and next_node == "execute":
                raise ValueError("调用参数包含已脱敏内容，不能用脱敏值恢复执行")
            if run.adaptive:
                if not isinstance(saved.get("agent_state"), dict):
                    raise ValueError("自适应循环缺少恢复状态")
                run.agent_state = saved["agent_state"]
                run.agent_state["planning_tokens"] = max(run.agent_state["planning_tokens"],
                    json.loads(agent.planner_state_json or "{}").get("planning_tokens", 0))
            for name in LOOP_FIELDS:
                setattr(run, name, saved["loop"][name])
            run.used_call_ids = set(saved["used_call_ids"])
            run.call_ledger._blockers_by_fingerprint = saved["blockers"]
            if saved.get("plan") is not None:
                run.plan = saved["plan"]
            if saved.get("workflow_result") is not None:
                run.workflow_result = saved["workflow_result"]
            for name in ("planning_rounds_used", "tool_calls_used", "replans_used"):
                setattr(run.budget, name, saved["budget"][name])
            run.budget.tool_calls_used = max(run.budget.tool_calls_used, self._attempts(db, agent.id))
            # 持久化绝对截止时间；进程退出和排队等待都不能给工具阶段补回预算。
            self.wall_deadline = datetime.fromisoformat(saved["wall_deadline"])
            remaining = (aware(self.wall_deadline) - utcnow()).total_seconds()
            run.budget.started_at = time.perf_counter() - run.budget.policy.max_wall_clock_seconds + remaining
            self.round_index = run.round_index
            if run.adaptive:
                self._mark_stale_sources(db, agent, run.sources)
            else:
                self._validate_sources(db, agent, run.sources)
            run.service.executor.action_guard.remember_sources(run.sources)
            self._validate_plan(db, run.service.executor, getattr(run, "plan", None), saved.get("tool_snapshots", {}))
            # 先前轮次已完成也必须按当前权限复核，不能只检查最后一轮。
            from app.services.tools.catalog import ToolCatalog
            from app.services.tools.credentials import ToolCredentialResolver
            from app.services.tools.schemas import PlannedToolCall
            catalog = ToolCatalog(db=db, user_id=run.service.executor.user_id, project_id=run.service.executor.project_id)
            resolver = ToolCredentialResolver(db)
            for step in db.scalars(select(AgentStep).where(AgentStep.run_id == agent.id, AgentStep.sequence > 0)):
                if step.attempts == 0:
                    continue
                state = json.loads(step.result_json or "{}")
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
                    ToolInvocationRuntime.validate_artifact(agent, step, artifact)
                    ToolInvocationRuntime.verify_artifact_content(artifact)
                if artifact and next_node == "execute":
                    from app.services.tools.quality import is_usable_tool_result
                    response, _ = codec.loads(artifact.content_json)
                    if run.adaptive:
                        self._mark_stale_sources(db, agent, response.sources)
                        response.sources = [source for source in response.sources if not source.metadata.get("agent_evidence_stale")]
                    else:
                        self._validate_sources(db, agent, response.sources)
                    if remaining <= 0 and is_usable_tool_result(response):
                        # 工具截止时间可能在Worker离线时耗尽；已提交有效证据仍可用于部分回答。
                        run.service._merge_sources(run.sources, response.sources)
                        run.service.executor.action_guard.remember_sources(response.sources)
            return next_node

    @staticmethod
    def _attempts(db, agent_id):
        return db.scalar(select(func.coalesce(func.sum(AgentStep.attempts), 0)).where(
            AgentStep.run_id == agent_id, AgentStep.sequence > 0)) or 0

    def attempts_used(self):
        with self.sessions() as db:
            _, agent = self._lock(db)
            return self._attempts(db, agent.id)

    @classmethod
    def _mark_stale_sources(cls, db, agent, sources):
        for source in sources:
            try:
                cls._validate_sources(db, agent, [source], check_revision=True)
            except ValueError:
                source.metadata["agent_evidence_stale"] = True
                source.used_in_prompt = False

    def wait_result(self, round_index, refs):
        with self.sessions() as db:
            chat, agent = self._lock(db)
            waiting = wait_metadata(chat)
            if waiting.get("round") != round_index or waiting.get("refs") != refs or not waiting.get("claimed_at"):
                return None
            states = wait_states(db, chat, refs, utcnow())
            from app.services.tools.schemas import PlannedToolCall
            sources = []
            for state in states:
                if state["kind"] != "approval" or state["status"] != "consumed":
                    continue
                step = db.scalar(select(AgentStep).where(AgentStep.run_id == agent.id,
                    AgentStep.call_id == f"{round_index}:{state['call_id']}"))
                if not step:
                    continue
                receipt = json.loads(step.result_json).get("business_receipt")
                if receipt != {"kind": "file_edit", "id": state["id"]}:
                    continue
                call = PlannedToolCall(state["call_id"], step.tool_key, "workspace", "workspace_file", step.tool_key,
                    1, "", arguments=json.loads(step.arguments_json))
                restored = restore_business_receipt(db, agent, call, receipt)
                if restored and restored[0].status == "success":
                    sources.extend(restored[0].sources)
            delay = datetime.fromisoformat(waiting["claimed_at"]) - datetime.fromisoformat(waiting["parked_at"])
            return states, sources, delay

    def record_agent_progress(self, run, stage):
        with self.sessions() as db:
            chat, agent = self._lock(db)
            state = json.loads(agent.planner_state_json or "{}")
            marker = [run.round_index, stage]
            if marker in state.get("progress_markers", []):
                return
            state.setdefault("progress_markers", []).append(marker)
            agent.planner_state_json = json.dumps(state)
            ChatRunService(db)._event(chat, {"type": "tool_agent_progress",
                "stage": stage, "round": run.round_index, "action": getattr(run.plan, "agent_action", None),
                "tool_calls": run.budget.tool_calls_used, "observed_sources": len(run.sources),
                "compactions": run.agent_state["compactions"]})
            db.commit()

    def reserve_planning_tokens(self, tokens, maximum):
        with self.sessions() as db:
            _, agent = self._lock(db)
            state = json.loads(agent.planner_state_json or "{}")
            total = state.get("planning_tokens", 0) + tokens
            if total > maximum:
                return None
            state["planning_tokens"] = total
            agent.planner_state_json = json.dumps(state)
            db.commit()
            return total

    def checkpoint_state(self, run):
        """构造图节点的结构化输出。正式产物通过已校验的引用还原。"""
        if self.storage_failed:
            # 持久化失败不能被Workflow误当成普通工具故障后继续规划副作用操作。
            raise ChatLeaseLost()
        self.wall_deadline = self.wall_deadline or utcnow() + timedelta(milliseconds=run.budget.remaining_wall_clock_ms)
        plan = getattr(run, "plan", None)
        snapshots = {call.tool_key: tool_execution_snapshot(run.service.registry.get(call.tool_key))
                     for call in plan.calls if run.service.registry.get_or_none(call.tool_key)} if plan else {}
        saved = {"version": VERSION, "policy": self.policy, "skill": self.skill,
            "loop": {name: getattr(run, name) for name in LOOP_FIELDS}, "used_call_ids": sorted(run.used_call_ids),
            "plan": plan, "workflow_result": getattr(run, "workflow_result", None),
            "blockers": run.call_ledger._blockers_by_fingerprint,
            "budget": {name: getattr(run.budget, name) for name in ("planning_rounds_used", "tool_calls_used", "replans_used")},
            "wall_deadline": self.wall_deadline.isoformat(), "tool_snapshots": snapshots}
        if run.adaptive:
            saved["agent_state"] = run.agent_state
        # 凭据形状的调用参数不能在脱敏后被当成原始参数重放。
        saved["parameters_redacted"] = any(redact_sensitive_arguments(call.arguments) != call.arguments for call in plan.calls) if plan else False
        with self.sessions() as db:
            _, agent = self._lock(db)
            state = ChatToolSnapshotCodec(db, agent).pack(saved)
        self.round_index = run.round_index
        return state

    def record_plan(self, run):
        with self.sessions() as db:
            _, agent = self._lock(db)
            self._save_plan(db, agent, run, run.plan)
            db.commit()

    def record_outcomes(self, run):
        if self.storage_failed:
            raise ChatLeaseLost()
        with self.sessions() as db:
            _, agent = self._lock(db)
            self._record_outcomes(db, agent, run)
            db.commit()

    def finish(self):
        """提交业务终态。重跑图的收尾节点时保留第一次提交的时间。"""
        with self.sessions() as db:
            _, agent = self._lock(db)
            if agent.status == "succeeded":
                return
            coordinator = db.get(AgentStep, self.coordinator_id)
            coordinator.status, coordinator.finished_at = "succeeded", utcnow()
            coordinator.lease_owner, coordinator.lease_expires_at = None, None
            agent.status, agent.finished_at = "succeeded", utcnow()
            agent.state_version += 1
            for step in db.scalars(select(AgentStep).where(AgentStep.run_id == agent.id,
                    AgentStep.sequence > 0, AgentStep.status == "running")):
                step.status, step.error_code = "blocked", "recovery_outcome_unknown"
                step.finished_at, step.lease_owner, step.lease_expires_at = utcnow(), None, None
            db.commit()

    def _save_plan(self, db, agent, run, plan):
        """计划的所有步骤先落库；依赖阻断也能看到Step，不伪装成真实工具请求。"""
        from app.services.tools.workflow import ToolWorkflowService
        for call in plan.calls:
            call_id = f"{run.round_index}:{call.call_id}"
            if len(call_id) > 128:
                raise ValueError("调用标识超过持久化限制")
            existing = db.scalar(select(AgentStep.id).where(AgentStep.run_id == agent.id, AgentStep.call_id == call_id))
            definition = run.service.registry.get_or_none(call.tool_key)
            if existing or not definition:
                continue
            sequence = (db.scalar(select(func.max(AgentStep.sequence)).where(AgentStep.run_id == agent.id)) or 0) + 1
            if sequence > agent.max_steps:
                raise ValueError("计划步骤超过持久化上限")
            db.add(AgentStep(run_id=agent.id, sequence=sequence, call_id=call_id, tool_key=call.tool_key,
                arguments_json=json.dumps(redact_sensitive_arguments(call.arguments), ensure_ascii=False),
                arguments_hash=ToolWorkflowService.call_fingerprint_for(call).split(":", 1)[1],
                depends_on_json=json.dumps(call.depends_on), result_bindings_json=json.dumps([asdict(b) for b in call.result_bindings]),
                result_json=json.dumps({"tool_snapshot": tool_execution_snapshot(definition)}), status="planned"))
            db.flush()
            agent.current_step = sequence

    @staticmethod
    def _record_outcomes(db, agent, run):
        for outcome in run.workflow_result.step_outcomes:
            step = db.scalar(select(AgentStep).where(AgentStep.run_id == agent.id,
                AgentStep.call_id == f"{run.round_index}:{outcome.call_id}"))
            if step is None:
                continue
            state = json.loads(step.result_json or "{}")
            state["outcome"] = outcome.to_trace_payload()
            step.result_json = json.dumps(state)
            if step.attempts == 0:
                step.status, step.error_code, step.finished_at = outcome.execution_status, outcome.error_category[:64] or None, utcnow()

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
            executor.action_guard.remember_sources(result.sources)
            events.append(ToolTraceEvent(type="tool_result_reused", payload={"call_id": call.call_id,
                "tool_key": call.tool_key, "agent_run_id": self.agent_id, "original_result_snapshot": True,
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
                await asyncio.to_thread(self._complete_call, decision[1], result)
        except Exception:
            self.storage_failed = True
            raise ChatLeaseLost() from None
        return result

    def lock_business_step(self, db, step_id):
        _, agent = self._lock(db)
        step = db.get(AgentStep, step_id, populate_existing=True)
        if (not step or step.run_id != agent.id or step.status != "running"
                or step.lease_owner != self.claim.owner or step.lease_version != self.claim.version):
            raise ChatLeaseLost()
        return step

    def _begin_call(self, executor, call):
        from app.services.tools.workflow import ToolWorkflowService
        key = f"{self.round_index}:{call.call_id}"
        if len(key) > 128:
            return "blocked", "调用标识过长，无法建立可恢复步骤。"
        with self.sessions() as db:
            _, agent = self._lock(db)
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
                    require_plugin_skill_scope(db, agent.user_id, agent.project_id, self.skill["skill_key"])
                except SkillCatalogError:
                    return "blocked", "Skill 的版本或项目授权已变化。"
            step = db.scalar(select(AgentStep).where(AgentStep.run_id == agent.id, AgentStep.call_id == key))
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
                        ToolInvocationRuntime.validate_artifact(agent, step, artifact)
                        ToolInvocationRuntime.verify_artifact_content(artifact)
                    restored = restore_business_receipt(db, agent, call, state["business_receipt"])
                    if not restored:
                        return "blocked", "已有业务动作的结果需要核实。"
                    if not artifact:
                        self._store_result(db, agent, step, restored)
                        db.commit()
                    return "reused", restored, "business_receipt"
                decision = ToolInvocationRuntime.reconcile(agent, step, definition, artifact=artifact,
                    artifact_expected=bool(state.get("artifact_id")), active_owner=self.claim.owner, active_version=self.claim.version)
                if decision.action == "reuse":
                    restored = codec.loads(artifact.content_json)
                    try:
                        self._validate_sources(db, agent, restored[0].sources, check_revision=bool(self.policy and self.policy["mode"] == "auto"))
                    except ValueError:
                        if self.policy and self.policy["mode"] == "auto":
                            return "blocked", "旧结果引用的资料版本已改变，请重新读取当前资料。"
                        raise
                    return "reused", restored
                if decision.action == "block":
                    return "blocked", decision.reason
            else:
                sequence = (db.scalar(select(func.max(AgentStep.sequence)).where(AgentStep.run_id == agent.id)) or 0) + 1
                if sequence > agent.max_steps:
                    return "blocked", "持久化工具步骤已达到上限。"
                step = AgentStep(run_id=agent.id, sequence=sequence, call_id=key, tool_key=call.tool_key,
                    arguments_json=json.dumps(redact_sensitive_arguments(call.arguments), ensure_ascii=False),
                    arguments_hash=signature, status="running", attempts=0, max_attempts=3,
                    depends_on_json=json.dumps(call.depends_on), result_bindings_json=json.dumps([asdict(b) for b in call.result_bindings]),
                    result_json=json.dumps({"tool_snapshot": tool_execution_snapshot(definition)}))
                db.add(step)
                db.flush()
                agent.current_step = sequence
            if not definition.read_only and not step.attempts:
                blocked, restored, receipt = self._prior_business_action(db, agent, step, definition, call, signature)
                if restored:
                    state = json.loads(step.result_json or "{}")
                    state["business_receipt"] = receipt
                    step.result_json = json.dumps(state)
                    step.arguments_hash = signature
                    step.arguments_json = json.dumps(redact_sensitive_arguments(call.arguments), ensure_ascii=False)
                    self._store_result(db, agent, step, restored)
                    db.commit()
                    return "reused", restored
                if blocked:
                    return "blocked", "相同业务动作已发起或目标仍待核实，请查看原回执。"
            if definition.read_only and not step.attempts and self._reuse_allowed(db, executor, resolver, definition, call):
                restored = self._reusable_read(db, agent, step, definition, call, signature)
                if restored:
                    step.arguments_hash = signature
                    step.arguments_json = json.dumps(redact_sensitive_arguments(call.arguments), ensure_ascii=False)
                    self._store_result(db, agent, step, restored)
                    db.commit()
                    return "reused", restored, "read_within_run"
            if self.policy and self._attempts(db, agent.id) >= self.policy["max_total_tool_calls"]:
                return "blocked", "该任务实际工具请求已达到总预算，不再发起新的调用。"
            step.arguments_hash = signature
            step.arguments_json = json.dumps(redact_sensitive_arguments(call.arguments), ensure_ascii=False)
            try:
                ToolInvocationRuntime.start_attempt(agent, step, owner=self.claim.owner,
                    lease_version=self.claim.version, lease_expires_at=utcnow() + timedelta(seconds=45))
            except InvocationRuntimeError as exc:
                return "blocked", str(exc)
            step_id = step.id
            db.commit()
            return "execute", step_id

    @classmethod
    def _reusable_read(cls, db, agent, step, definition, call, signature):
        from app.services.agent_artifact_store import AgentArtifactStore

        if definition.risk_level != "low" or call.arguments.get("refresh") is True:
            return None
        ttl = {"workspace.files.read": 0, "agent.artifacts.read": 0, "web.tavily.search": 120,
               "web.exa.search": 120, "amap.maps.weather": 60}.get(call.tool_key)
        if ttl is None:
            return None
        previous = db.scalar(select(AgentStep).where(AgentStep.run_id == agent.id,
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
            ToolInvocationRuntime.validate_artifact(agent, previous, artifact)
            ToolInvocationRuntime.verify_artifact_content(artifact)
            result, _ = codec.loads(artifact.content_json)
            if not is_usable_tool_result(result):
                return None
            cls._validate_sources(db, agent, result.sources, check_revision=True)
            if call.tool_key == "agent.artifacts.read":
                original = db.get(AgentArtifact, call.arguments["artifact_id"])
                origin_run = db.get(AgentRun, original.run_id) if original else None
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
    def _prior_business_action(db, agent, step, definition, call, signature):
        # _lock 已锁定父任务，计划中预先登记的步骤也经过这里。版本变化不产生新的同一替换动作。
        def intent(arguments):
            return {key: value for key, value in arguments.items() if key != "expected_revision_id"}

        target = call.arguments.get("file_id")
        candidates = db.scalars(select(AgentStep).where(AgentStep.run_id == agent.id,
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
            return True, restore_business_receipt(db, agent, call, receipt), receipt
        return False, None, None

    _reuse_allowed = staticmethod(ToolInvocationRuntime.reuse_allowed)

    @staticmethod
    def _validate_sources(db, agent, sources, *, check_revision=False):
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
            if not isinstance(file_id, str) or not isinstance(expected_hash, str) or not agent.project_id:
                raise ChatToolStateUnavailable("文件证据缺少有效的来源版本")
            if (file_id, expected_hash) not in checked_files:
                item = db.scalar(select(ProjectFile).where(ProjectFile.id == file_id,
                    ProjectFile.user_id == agent.user_id, ProjectFile.project_id == agent.project_id)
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
            _, agent = self._lock(db)
            step = db.get(AgentStep, step_id, populate_existing=True)
            if (not step or step.run_id != agent.id or step.lease_version != self.claim.version
                    or step.lease_owner != self.claim.owner or step.status != "running"):
                raise ChatLeaseLost()
            self._store_result(db, agent, step, result)
            db.commit()

    @staticmethod
    def _store_result(db, agent, step, result):
        artifact = ToolInvocationRuntime.create_artifact(db, run=agent, step=step,
            artifact_type="chat_tool_result", content_json=codec.dumps(result),
            preview=f"{step.tool_key}：{result[0].status}", max_bytes=2 * 1024 * 1024)
        state = json.loads(step.result_json)
        response = result[0]
        step.status = InvocationOutcome.from_result(response).step_status
        state.update(artifact_id=artifact.id, quality_status=response.quality_status, result_status=response.status)
        step.result_json = json.dumps(state)
        step.finished_at, step.lease_owner, step.lease_expires_at = utcnow(), None, None

def ensure_tool_run(db, chat, conversation):
    """由领取事务建立恢复事实，避免领取成功到Worker初始化之间的崩溃空窗。"""
    agent = db.scalar(select(AgentRun).where(AgentRun.idempotency_key == ChatToolPersistence.key(chat.id)))
    if not agent:
        agent = AgentRun(user_id=chat.user_id, project_id=conversation.project_id, chat_run_id=chat.id,
            conversation_id=chat.conversation_id, assistant_message_id=chat.assistant_message_id,
            runtime_kind=RUNTIME, status="running", idempotency_key=ChatToolPersistence.key(chat.id),
            max_steps=128, current_step=0, input_json=json.dumps({
                "chat_run_id": chat.id, "generation_id": chat.generation_id, "runtime_engine": VERSION}))
        db.add(agent)
        db.flush()
        coordinator = AgentStep(run_id=agent.id, sequence=0, call_id="__tool_loop__",
            tool_key="runtime.chat_tool_loop", arguments_json="{}", arguments_hash="",
            status="running", max_attempts=3)
        db.add(coordinator)
        db.flush()
    else:
        coordinator = db.scalar(select(AgentStep).where(AgentStep.run_id == agent.id, AgentStep.sequence == 0))
        if not coordinator:
            raise ChatToolStateUnavailable("Chat工具运行缺少编排步骤")
    return agent, coordinator


def archive_partial_generation(db, chat):
    """与正文重置在同一事务保存旧生成片段，不伪装成可续接Token。"""
    agent = db.scalar(select(AgentRun).where(AgentRun.idempotency_key == ChatToolPersistence.key(chat.id)))
    if not agent:
        raise ValueError("缺少回答恢复记录，不能自动重新生成")
    coordinator = db.scalar(select(AgentStep).where(AgentStep.run_id == agent.id, AgentStep.sequence == 0))
    payload = codec.dumps({"attempt": chat.model_attempts, "content": chat.content,
        "reasoning_content": chat.reasoning_content, "sources": json.loads(chat.sources_json)})
    ToolInvocationRuntime.create_artifact(db, run=agent, step=coordinator,
        artifact_type="chat_generation_partial", content_json=payload,
        preview=f"第{chat.model_attempts}次生成中断：保留{len(chat.content)}字符", prompt_state="archived")


def close_tool_run(db, chat, status):
    """父任务收口时关闭未完成的工具记录，已完成工具产物不随生成失败作废。"""
    agent = db.scalar(select(AgentRun).where(AgentRun.idempotency_key == ChatToolPersistence.key(chat.id))
        .with_for_update().execution_options(populate_existing=True))
    if not agent or agent.status == "succeeded":
        return
    agent.status = "succeeded" if status == "succeeded" else "cancelled" if status == "cancelled" else "failed"
    agent.finished_at = utcnow()
    for step in db.scalars(select(AgentStep).where(AgentStep.run_id == agent.id,
            AgentStep.status.in_(("planned", "running", "pending")))):
        step.status = "succeeded" if step.sequence == 0 and status == "succeeded" else "cancelled" if status == "cancelled" else "failed"
        step.lease_owner, step.lease_expires_at, step.finished_at = None, None, utcnow()
