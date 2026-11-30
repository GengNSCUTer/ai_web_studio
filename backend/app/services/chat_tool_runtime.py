"""聊天工具账本统一受 ChatRun 的租约和生成版本约束。"""

import asyncio
from contextvars import ContextVar
from dataclasses import replace
from datetime import datetime
import hmac
import json
import time
from uuid import uuid4

from sqlalchemy import func, select

from app.models.agent_runtime import AgentApproval, AgentArtifact, AgentStep
from app.models.conversation import Conversation
from app.models.project import Project
from app.models.message import Message
from app.services.chat_agent_wait import wait_metadata, wait_states
from app.services.chat_run_service import ChatLeaseLost, ChatRunService
from app.services.runtime_lease import aware, utcnow
from app.services.tools import runtime_codec as codec
from app.services.tools.business_receipt import current_business_invocation, restore_business_receipt
from app.services.tools.quality import is_usable_tool_result
from app.services.tools.schemas import tool_execution_snapshot, ExternalSource, ToolTraceEvent, PlannedToolCall, redact_sensitive_arguments
from app.services.tool_invocation_runtime import (
    InvocationOutcome, InvocationReceipt, InvocationRuntimeError, ToolInvocationRuntime, current_invocation_runtime,
)


current_tool_persistence = current_invocation_runtime
_task_artifact = ContextVar("chat_tool_task_artifact", default=None)
_expected_catalog = ContextVar("chat_tool_expected_catalog", default=None)
_task_round = ContextVar("chat_tool_round", default=0)
MAX_INVOCATIONS = 128
VERSION = "langgraph_chat_tools_v6"
CHECKPOINT_SCHEMA = 6


class ChatToolStateUnavailable(ValueError):
    """没有可安全继续执行的工具状态。"""


class ChatToolPersistence:
    def __init__(self, sessions, claim):
        self.sessions, self.claim = sessions, claim
        self.policy = self.skill = None
        # 同一Run的短写入排队；网络调用仍并行。SQLite测试也不依赖无效的FOR UPDATE。
        self.write_lock = asyncio.Lock()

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

    def validate_state(self, state, context, *, next_node):
        """接管前核对业务事实，模型预算仍以已登记消耗为准。"""
        executor = context.service.executor
        self.policy = context.service.run_policy.to_public_dict()
        self.skill = context.skill_context.to_public_dict() if context.skill_context else None
        with self.sessions() as db:
            chat = self._lock(db)
            planning_tokens = json.loads(chat.tool_progress_json or "{}").get("planning_tokens", 0)
            if state is None:
                if chat.tool_finished_at is not None or db.scalar(select(AgentStep.id).where(
                        AgentStep.chat_run_id == chat.id).limit(1)) is not None:
                    raise ChatToolStateUnavailable("工具运行缺少恢复数据，不能重新规划旧任务")
                return planning_tokens, []
            if state.get("checkpoint_schema") != CHECKPOINT_SCHEMA:
                raise ChatToolStateUnavailable("不支持的工具检查点版本")
            if state["policy"] != self.policy or state["skill"] != self.skill:
                raise ChatToolStateUnavailable("工具策略、Skill 或预算已变化，不能继续旧计划")
            executing = next_node in {"execute", "wave"}
            verify = self._evidence_verifier(db, chat, executor)
            sources = self._hydrate_evidence(state["sources"], verify, allow_stale=context.adaptive or next_node == "wait")
            executor.action_guard.remember_sources(sources)
            self._validate_plan(db, executor, state.get("plan"), state.get("tool_snapshots", {}))
            recover_evidence = []
            if executing and time.perf_counter() >= state["budget"].deadline:
                for step in db.scalars(select(AgentStep).where(AgentStep.chat_run_id == chat.id, AgentStep.sequence > 0)):
                    artifact_id = json.loads(step.result_json or "{}").get("artifact_id")
                    if not artifact_id:
                        continue
                    try:
                        response, _ = verify(artifact_id)
                    except InvocationRuntimeError as exc:
                        if context.adaptive and exc.code in {"artifact_scope_changed", "approval_state_changed"}:
                            continue
                        raise
                    if is_usable_tool_result(response):
                        self._link_evidence(artifact_id, response.sources)
                        recover_evidence.extend(response.sources)
            return planning_tokens, recover_evidence

    @staticmethod
    def _attempts(db, chat_id):
        return db.scalar(select(func.coalesce(func.sum(AgentStep.attempts), 0)).where(
            AgentStep.chat_run_id == chat_id, AgentStep.sequence > 0)) or 0

    def attempts_used(self):
        with self.sessions() as db:
            chat = self._lock(db)
            return self._attempts(db, chat.id)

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

    def record_agent_progress(self, state, stage):
        with self.sessions() as db:
            chat = self._lock(db)
            progress = json.loads(chat.tool_progress_json or "{}")
            marker = [state["round_index"], stage]
            if marker in progress.get("progress_markers", []):
                return
            progress.setdefault("progress_markers", []).append(marker)
            chat.tool_progress_json = json.dumps(progress)
            ChatRunService(db)._event(chat, {"type": "tool_agent_progress",
                "stage": stage, "round": state["round_index"], "action": getattr(state["plan"], "agent_action", None),
                "tool_calls": state["budget"].tool_calls_used, "observed_sources": len(state["sources"]),
                "compactions": state["agent_state"]["compactions"]})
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

    @staticmethod
    def _argument_hash(secrets, arguments):
        canonical = json.dumps(arguments, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
        # 使用带密钥的指纹，检查点中的引用不能用来离线猜测低熵参数。
        return hmac.digest(secrets.secret.encode(), b"chat-tool-arguments\0" + canonical.encode(), "sha256").hex()

    def protect_plan_arguments(self, plan, round_index):
        from app.services.secret_service import SecretService

        pending = [(call, safe) for call in plan.calls
                   if (safe := redact_sensitive_arguments(call.arguments)) != call.arguments]
        if not pending:
            return
        secrets = SecretService()
        with self.sessions() as db:
            chat = self._lock(db)
            progress = json.loads(chat.tool_progress_json or "{}")
            protected = progress.setdefault("protected_arguments", {})
            references = []
            for call, safe in pending:
                reference = uuid4().hex
                if reference in protected:
                    raise ChatToolStateUnavailable("受保护的工具参数引用已存在")
                fingerprint = self._argument_hash(secrets, call.arguments)
                envelope = {"run_id": chat.id, "round": round_index, "call_id": call.call_id,
                            "tool_key": call.tool_key, "arguments_hash": fingerprint, "arguments": call.arguments}
                protected[reference] = secrets.encrypt(json.dumps(envelope, ensure_ascii=False, allow_nan=False))
                references.append((call, safe, (reference, fingerprint)))
            chat.tool_progress_json = json.dumps(progress)
            db.commit()
            for call, safe, reference in references:
                call.arguments, call._argument_ref = safe, reference

    def restore_plan_arguments(self, plan, round_index):
        from app.services.secret_service import SecretService

        secrets = SecretService()
        with self.sessions() as db:
            chat = self._lock(db)
            protected = json.loads(chat.tool_progress_json or "{}").get("protected_arguments", {})
            restored = []
            for call in plan.calls:
                if call._argument_ref is None:
                    continue
                try:
                    reference, fingerprint = call._argument_ref
                    token = protected.get(reference)
                    raw = secrets.decrypt(token) if isinstance(token, str) and token.startswith(secrets.PREFIX) else None
                    envelope = json.loads(raw) if raw else {}
                    arguments = envelope.get("arguments")
                    identity = (envelope.get("run_id"), envelope.get("round"), envelope.get("call_id"),
                                envelope.get("tool_key"), envelope.get("arguments_hash"))
                    if (identity != (chat.id, round_index, call.call_id, call.tool_key, fingerprint)
                            or not isinstance(arguments, dict)
                            or not hmac.compare_digest(self._argument_hash(secrets, arguments), fingerprint)
                            or redact_sensitive_arguments(arguments) != call.arguments):
                        raise ValueError()
                except (ValueError, TypeError, AttributeError):
                    raise ChatToolStateUnavailable("受保护的工具参数引用与当前调用不匹配") from None
                restored.append((call, arguments))
            for call, arguments in restored:
                call.arguments = arguments
        return plan

    @staticmethod
    def clear_protected_arguments(chat):
        progress = json.loads(chat.tool_progress_json or "{}")
        if "protected_arguments" in progress:
            progress.pop("protected_arguments")
            chat.tool_progress_json = json.dumps(progress)

    def hydrate_evidence(self, groups, executor, *, allow_stale=False):
        """当前事务复核证据。引用和已展开对象都从权威业务记录读取。"""
        if not any(groups):
            return groups
        with self.sessions() as db:
            chat = self._lock(db)
            verify = self._evidence_verifier(db, chat, executor)
            return [self._hydrate_evidence(entries, verify, allow_stale=allow_stale) for entries in groups]

    def verify_answer_evidence(self, entries, executor):
        try:
            self.hydrate_evidence([entries], executor)
        except InvocationRuntimeError as exc:
            raise ChatToolStateUnavailable(str(exc)) from exc

    def _evidence_verifier(self, db, chat, executor, *, defer_approval=False):
        from app.services.tools.catalog import ToolCatalog

        self._verify_skill(db, chat)
        catalog = ToolCatalog(db=db, user_id=chat.user_id, project_id=chat.project_id)
        verified = {}

        def verify(artifact_id, *, source=None, expected_call=None, round_index=None):
            if artifact_id is not None and artifact_id in verified:
                return verified[artifact_id]
            artifact = db.get(AgentArtifact, artifact_id) if artifact_id is not None else None
            if source is not None:
                if source.source_type != "workspace_file_revision" or source.provider != "workspace":
                    raise ChatToolStateUnavailable("工具证据缺少可复核的业务回执")
                candidates = db.scalars(select(AgentStep).where(AgentStep.chat_run_id == chat.id,
                    AgentStep.tool_key == source.metadata.get("tool_key")))
                step = next((item for item in candidates if item.call_id.partition(":")[2] == source.metadata.get("call_id")), None)
            else:
                step = db.get(AgentStep, artifact.step_id) if artifact else None
            if not step or step.chat_run_id != chat.id:
                raise ChatToolStateUnavailable("工具证据不属于当前运行")
            if expected_call and (step.call_id != f"{round_index}:{expected_call.call_id}" or step.tool_key != expected_call.tool_key):
                raise ChatToolStateUnavailable("工具任务引用的业务产物与调用不匹配")
            saved = json.loads(step.result_json or "{}")
            call = expected_call or PlannedToolCall(step.call_id.partition(":")[2], step.tool_key, "", "", step.tool_key,
                1, "", arguments=json.loads(step.arguments_json))
            definition = catalog.get_or_none(step.tool_key)
            if self.skill and step.tool_key not in self.skill["allowed_tool_keys"]:
                raise ChatToolStateUnavailable("工具已不在当前 Skill 权限内")
            if source is not None:
                receipt = saved.get("business_receipt")
                restored = restore_business_receipt(db, chat, call, receipt)
                if (not restored or restored[0].status != "success"
                        or restored[0].sources[0].metadata.get("revision_id") != source.metadata.get("revision_id")):
                    raise ChatToolStateUnavailable("文件写入回执已变化")
                self._validate_sources(db, chat, restored[0].sources, check_revision=True)
                self._verify_call_access(db, executor, definition, call, saved)
                return restored
            if saved.get("artifact_id") != artifact_id or artifact.artifact_type != "chat_tool_result":
                raise ChatToolStateUnavailable("工具检查点引用的已提交产物不可用")
            try:
                result = ToolInvocationRuntime.resolve_verified_artifact(db, chat, step, artifact,
                    executor=executor, definition=definition, call=call, snapshot=saved.get("tool_snapshot"),
                    decode=codec.loads, sources=lambda result: (item for item in result[0].sources if
                        not (defer_approval and result[0].status == "confirmation_required")),
                    verify_access=lambda result: bool(result[0].sources) or result[0].status in {"success", "confirmation_required"})
            except InvocationRuntimeError as exc:
                verified[artifact_id] = exc
                raise
            verified[artifact_id] = result
            return result

        def resolve(artifact_id, **kwargs):
            if isinstance(error := verified.get(artifact_id), InvocationRuntimeError):
                raise error
            return verify(artifact_id, **kwargs)

        return resolve

    def _verify_skill(self, db, chat):
        if not self.skill:
            return
        from app.services.plugin_service import require_plugin_skill_scope
        from app.services.skill_catalog import SkillCatalog, SkillCatalogError

        try:
            require_plugin_skill_scope(db, chat.user_id, chat.project_id, self.skill["skill_key"])
            if self.skill.get("manifest_digest"):
                skill = SkillCatalog().resolve_for_execution(db=db, user_id=chat.user_id,
                    project_id=chat.project_id, skill_key=self.skill["skill_key"])
                if skill.to_public_dict() != self.skill:
                    raise ChatToolStateUnavailable("Skill 版本或项目授权已变化")
        except SkillCatalogError as exc:
            raise ChatToolStateUnavailable("Skill 版本或项目授权已变化") from exc

    @staticmethod
    def _verify_call_access(db, executor, definition, call, saved):
        from app.services.tools.credentials import ToolCredentialResolver

        if definition is None or not ToolInvocationRuntime.reuse_allowed(db, executor, ToolCredentialResolver(db), definition, call):
            raise ChatToolStateUnavailable("当前权限、凭据或资源范围已变化")
        ToolInvocationRuntime.verify_snapshot(definition, saved.get("tool_snapshot"))

    @staticmethod
    def _hydrate_evidence(entries, verify, *, allow_stale):
        sources = []
        for entry in entries:
            obj = isinstance(entry, ExternalSource)
            ref = entry._checkpoint_ref if obj else entry["ref"]
            stale = entry.metadata.get("agent_evidence_stale", False) if obj else entry["stale"]
            used = entry.used_in_prompt if obj else entry["used_in_prompt"]
            try:
                if stale:
                    raise InvocationRuntimeError("approval_state_changed", "证据已被当前回执替代")
                if ref is None:
                    response, _ = verify(None, source=entry)
                    current = response.sources[0]
                else:
                    artifact_id, index = ref
                    response, _ = verify(artifact_id)
                    if type(index) is not int or not 0 <= index < len(response.sources):
                        raise ChatToolStateUnavailable("工具证据引用超出产物范围")
                    current = response.sources[index]
                source = replace(current, metadata=dict(current.metadata), used_in_prompt=used, _checkpoint_ref=ref)
            except InvocationRuntimeError as exc:
                if not (allow_stale and exc.code in {"artifact_scope_changed", "approval_state_changed"} or stale):
                    raise
                # 保留引用供检查点重放，清除旧正文和结构化字段。
                source = ExternalSource("stale_tool_evidence", "tool_runtime", "", "", used_in_prompt=False,
                    metadata={"agent_evidence_stale": True}, _checkpoint_ref=ref)
            sources.append(source)
        return sources

    def encode_evidence(self, sources):
        return codec.sanitize(self._checkpoint_evidence(sources))

    @staticmethod
    def encode_events(events):
        return [event if isinstance(event, dict) or event._checkpoint_ref is None else {"event_ref": event._checkpoint_ref} for event in events]

    def hydrate_events(self, events):
        if all(isinstance(event, ToolTraceEvent) for event in events):
            return events
        with self.sessions() as db:
            chat = self._lock(db)
            result, artifacts = [], {}
            for entry in events:
                if isinstance(entry, ToolTraceEvent):
                    result.append(entry)
                    continue
                artifact_id, index = entry["event_ref"]
                _, stored = self._load_artifact(db, chat, artifact_id, artifacts)
                if type(index) is not int or not 0 <= index < len(stored):
                    raise ChatToolStateUnavailable("工具事件引用超出产物范围")
                result.append(replace(stored[index], _checkpoint_ref=(artifact_id, index)))
            return result

    def finish(self):
        """提交业务终态。重跑图的收尾节点时保留第一次提交的时间。"""
        with self.sessions() as db:
            chat = self._lock(db)
            if chat.tool_finished_at is not None:
                return
            chat.tool_finished_at = utcnow()
            self.clear_protected_arguments(chat)
            for step in db.scalars(select(AgentStep).where(AgentStep.chat_run_id == chat.id,
                    AgentStep.sequence > 0, AgentStep.status == "running")):
                step.status, step.error_code = "blocked", "recovery_outcome_unknown"
                step.finished_at = utcnow()
            db.commit()

    def verify_plan(self, executor, plan, snapshots):
        with self.sessions() as db:
            chat = self._lock(db)
            self._verify_skill(db, chat)
            self._validate_plan(db, executor, plan, snapshots)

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

    async def checkpoint_reply(self, execute, call, *, expected, round_index):
        """原生 Task 保存业务产物引用；未提交业务产物的结果直接入图。"""
        token = _task_artifact.set(None)
        catalog_token = _expected_catalog.set(expected.catalog)
        round_token = _task_round.set(round_index)
        try:
            response, events = await execute(call)
            artifact_id = _task_artifact.get()
        finally:
            _task_artifact.reset(token)
            _expected_catalog.reset(catalog_token)
            _task_round.reset(round_token)
        reply = InvocationReceipt(artifact_id=artifact_id) if artifact_id else InvocationReceipt(response=response)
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
        return [source if isinstance(source, dict) or source._checkpoint_ref is None else {
            "ref": source._checkpoint_ref, "used_in_prompt": source.used_in_prompt,
            "stale": source.metadata.get("agent_evidence_stale", False),
        } for source in sources]

    @classmethod
    def _load_artifact(cls, db, chat, artifact_id, artifacts):
        if artifact_id not in artifacts:
            artifact = db.get(AgentArtifact, artifact_id)
            step = db.get(AgentStep, artifact.step_id) if artifact and artifact.step_id else None
            if (not step or not artifact or step.chat_run_id != chat.id
                    or json.loads(step.result_json or "{}").get("artifact_id") != artifact.id):
                raise ChatToolStateUnavailable("工具检查点引用的已提交产物不可用")
            cls._verify_result_artifact(chat, step, artifact)
            artifacts[artifact_id] = codec.loads(artifact.content_json)
        return artifacts[artifact_id]

    def read_checkpoint_reply(self, executor, call, reply, round_index):
        """读取已提交结果并复核当前授权；这里没有执行器或外部调用。"""
        with self.sessions() as db:
            chat = self._lock(db)
            events = reply["events"]
            if "artifact_id" not in reply:
                response = reply["response"]
                if response.sources:
                    raise ChatToolStateUnavailable("工具响应缺少可复核的业务产物")
                return response, events
            artifact_id = reply["artifact_id"]
            verify = self._evidence_verifier(db, chat, executor, defer_approval=True)
            try:
                response, stored_events = verify(artifact_id, expected_call=call, round_index=round_index)
            except InvocationRuntimeError as exc:
                if self.policy and self.policy["mode"] == "auto" and exc.code == "artifact_scope_changed":
                    return executor._skipped(call, "旧结果引用的资料版本已改变，请重新读取当前资料。")
                raise
            events = [replace(event, _checkpoint_ref=(artifact_id, index)) for index, event in enumerate(stored_events)] + events
            self._link_evidence(artifact_id, response.sources)
            return response, events

    async def execute(self, executor, call, execute):
        """逐调用先保存意图、后原子提交结果；并行分支各自使用独立短Session。"""
        from app.services.tools.db_boundary import release_read_transaction
        release_read_transaction(executor.db)
        try:
            async with self.write_lock:
                decision = await asyncio.to_thread(self._begin_call, executor, call)
        except (ChatToolStateUnavailable, ChatLeaseLost):
            raise
        except Exception:
            raise ChatToolStateUnavailable("无法可靠提交工具调用状态") from None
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
        except (ChatToolStateUnavailable, ChatLeaseLost):
            raise
        except Exception:
            raise ChatToolStateUnavailable("无法可靠提交工具调用状态") from None
        return result

    def lock_business_step(self, db, step_id):
        chat = self._lock(db)
        step = db.get(AgentStep, step_id, populate_existing=True)
        if (not step or step.chat_run_id != chat.id or step.status != "running"
                or step.lease_version != self.claim.version):
            raise ChatLeaseLost()
        return step

    def _begin_call(self, executor, call):
        from app.services.tools.workflow import ToolWorkflowService
        key = f"{_task_round.get()}:{call.call_id}"
        if len(key) > 128:
            return "blocked", "调用标识过长，无法建立可恢复步骤。"
        with self.sessions() as db:
            chat = self._lock(db)
            # 在线Catalog和凭据使用本线程独立Session重建，不能跨线程共享Executor的Session。
            from app.services.tools.catalog import ToolCatalog
            from app.services.tools.credentials import ToolCredentialResolver
            catalog = ToolCatalog(db=db, user_id=executor.user_id, project_id=executor.project_id)
            definition = catalog.get_or_none(call.tool_key)
            initial = (_expected_catalog.get() or executor.catalog).get_or_none(call.tool_key)
            if definition is None or initial is None or tool_execution_snapshot(definition) != tool_execution_snapshot(initial):
                return "blocked", "工具定义已变化或不再可用。"
            scoped = executor.catalog.get_or_none(call.tool_key)
            if scoped is None or tool_execution_snapshot(definition) != tool_execution_snapshot(scoped):
                return "blocked", "调用期间工具定义已变化。"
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
                        artifact_id = self._store_result(db, chat, step, restored)
                        db.commit()
                    else:
                        artifact_id = artifact.id
                    return "reused", restored, "business_receipt", artifact_id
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
                    artifact_id = self._store_result(db, chat, step, restored)
                    db.commit()
                    return "reused", restored, "business_receipt", artifact_id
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

    _validate_sources = staticmethod(ToolInvocationRuntime.validate_sources)

    def _complete_call(self, step_id, result):
        with self.sessions() as db:
            chat = self._lock(db)
            step = db.get(AgentStep, step_id, populate_existing=True)
            if (not step or step.chat_run_id != chat.id or step.lease_version != self.claim.version
                    or step.status != "running"):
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
        step.finished_at = utcnow()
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
    ChatToolPersistence.clear_protected_arguments(chat)
    for step in db.scalars(select(AgentStep).where(AgentStep.chat_run_id == chat.id,
            AgentStep.status.in_(("planned", "running", "pending")))):
        step.status = "cancelled" if status == "cancelled" else "failed"
        step.finished_at = utcnow()
