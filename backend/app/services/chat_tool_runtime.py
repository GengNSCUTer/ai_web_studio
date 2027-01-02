"""聊天工具账本统一受 ChatRun 的租约和生成版本约束。"""

import asyncio
from contextvars import ContextVar
from copy import copy
from dataclasses import replace
from datetime import datetime
from types import SimpleNamespace
import hmac
import json
import time
from uuid import NAMESPACE_URL, uuid4, uuid5

from app.models.conversation import Conversation
from app.models.chat_run import ChatRun
from app.services.agent_artifact_store import AgentArtifactStore
from app.models.project import Project
from app.models.message import Message
from app.services.chat_tool_operations import WriteFence, find_operation, operations, replacement_fingerprint, save_operation, target_arguments
from app.services.chat_agent_wait import wait_metadata, wait_states
from app.services import agent_plugins, goal_control
from app.services.chat_run_service import ChatLeaseLost, ChatRunService
from app.services.runtime_lease import aware, utcnow
from app.services.tools import runtime_codec as codec
from app.services.tools.agent_goals import goal_progress
from app.services.tools.business_receipt import current_business_invocation, restore_business_receipt
from app.services.tools.run_policy import ToolRunBudget, ToolRunPolicy
from app.services.tools.quality import is_usable_tool_result
from app.services.tools.preconditions import EDIT, READ, current_revision_hash
from app.services.tools.schemas import tool_execution_snapshot, ExternalSource, ToolTraceEvent, PlannedToolCall, ToolCallResult, redact_sensitive_arguments
from app.services.tool_invocation_runtime import (
    InvocationOutcome, InvocationReceipt, InvocationRecoveryPolicy, InvocationRuntimeError, ToolInvocationRuntime, current_invocation_runtime,
)


current_tool_persistence = current_invocation_runtime
_task_artifact = ContextVar("chat_tool_task_artifact", default=None)
_expected_catalog = ContextVar("chat_tool_expected_catalog", default=None)
_task_round = ContextVar("chat_tool_round", default=0)
MAX_INVOCATIONS = 128
INLINE_READ_BYTES = 128 * 1024
VERSION = "langgraph_chat_tools_v8"
CHECKPOINT_SCHEMA = 7


class ChatToolStateUnavailable(ValueError):
    """没有可安全继续执行的工具状态。"""


class _FileUnavailable(ChatToolStateUnavailable):
    """不区分文件不存在、属于其他用户或不可读取。"""


async def charge_auxiliary_request():
    """计入同一轮的摘要、知识改写和回答复核，外部请求前结束事务。"""
    runtime = current_tool_persistence.get()
    if not isinstance(runtime, ChatToolPersistence) or not runtime.shared_budget:
        return

    def charge():
        with runtime.sessions() as db:
            runtime._lock(db)
            runtime._charge(db, requests=1)
            db.commit()

    await asyncio.to_thread(charge)


def _same_public_state(saved, expected):
    # Python 的普通相等比较会把 True、1 和 1.0 视为同一个值。
    if type(saved) is not type(expected):
        return False
    if isinstance(expected, dict):
        return saved.keys() == expected.keys() and all(_same_public_state(saved[k], v) for k, v in expected.items())
    if isinstance(expected, list):
        return len(saved) == len(expected) and all(_same_public_state(a, b) for a, b in zip(saved, expected))
    return saved == expected


def _review_verify_history(history, rows, limit):
    """重派前已送达的核对只保留双方任务、当时尝试和接收方的查读结果。"""
    if type(history) is not list or len(history) > limit:
        raise ChatToolStateUnavailable("协作核对历史无效")
    attempts = {row["id"]: row["attempt"] for row in rows
                if row["status"] != "cancelled" and row.get("reason") != "access_denied"}
    keys = ("sender", "sender_attempt", "recipient", "recipient_attempt", "recipient_read")
    verified = []
    for record in history:
        if (not isinstance(record, dict) or record.keys() != set(keys)
                or type(record["recipient_read"]) is not bool or record["sender"] == record["recipient"]):
            raise ChatToolStateUnavailable("协作核对记录无效")
        previous = False
        for side in ("sender", "recipient"):
            task, attempt = record[side], record[side + "_attempt"]
            if (not isinstance(task, str) or task not in attempts
                    or type(attempt) is not int or not 0 < attempt <= attempts[task]):
                raise ChatToolStateUnavailable("协作核对尝试无效")
            previous |= attempt < attempts[task]
        if not previous:
            raise ChatToolStateUnavailable("当前核对不能重复计入历史")
        verified.append({key: record[key] for key in keys})
    return verified


class ChatToolPersistence:
    def __init__(self, sessions, claim):
        self.sessions, self.claim = sessions, claim
        self.policy = self.skill = None
        self.parallel = False
        self.team_mode = False
        self.interactive_auto = False
        self.handoff = None
        self.pending_retry = None
        # 同一Run的短写入排队；网络调用仍并行。SQLite测试也不依赖无效的FOR UPDATE。
        self.write_lock = asyncio.Lock()

    @property
    def shared_budget(self):
        return self.parallel or self.team_mode

    def _remaining(self, chat):
        if self.team_mode:
            from app.services.team_budget import remaining
            return remaining(chat, child=False)
        from app.services.branch_service import remaining
        return remaining(chat)

    def shared_remaining(self):
        with self.sessions() as db:
            return self._remaining(self._lock(db))

    def planning_budget(self, budget):
        """每次模型请求按账本余额收紧提示与计划校验，不改写检查点的策略。"""
        from app.services.tools.agent_planning import AgentPlanningBudgetExhausted
        left = self.shared_remaining()
        if self.pending_retry:
            # 仅还原原请求渲染时的共享窗口。发送前仍须核对扣完两笔后的真实余额。
            left["requests"] += 2
        if not left["requests"] or not left["tools"]:
            raise AgentPlanningBudgetExhausted("shared_budget_exhausted")
        policy = budget.policy
        calls = min(policy.max_total_tool_calls, budget.tool_calls_used + left["tools"])
        rounds = min(policy.max_planning_rounds, budget.planning_rounds_used - 1 + left["requests"])
        return replace(budget, policy=replace(policy, max_planning_rounds=rounds, max_total_tool_calls=calls,
            max_calls_per_plan=min(policy.max_calls_per_plan, calls),
            max_parallel_calls=min(policy.max_parallel_calls, calls)))

    def _charge(self, db, *, requests=0, tools=0, tokens=0, progress=None):
        if self.team_mode:
            from app.services.team_budget import charge_parent
            chat = db.get(ChatRun, self.claim.run_id)
            charge_parent(chat, progress=progress, requests=requests, tools=tools, planning_tokens=tokens,
                          final=chat.phase in ("generate", "review"))
        if self.parallel:
            from app.services.branch_service import reserve
            if requests:
                from app.services.branch_analysis import verify_parent
                verify_parent(db, db.get(ChatRun, self.claim.run_id))
            reserve(db, self.claim.run_id, requests=requests, tools=tools)

    def _lock(self, db, *, provider_context=None):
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
        if request.get("team_mode") is True:
            from app.services import team_budget
            from app.services.branch_analysis import verify_provider
            if not team_budget.enabled(chat):
                raise ChatToolStateUnavailable("自主协作授权已变化")
            verify_provider(db, chat, context=provider_context)
        elif self.team_mode:
            raise ChatToolStateUnavailable("自主协作授权已变化")
        return chat

    def verify(self, *, bind_plugins=False):
        from app.services.chat_handoff import recheck
        with self.sessions() as db:
            chat = self._lock(db)
            self.team_mode = json.loads(chat.request_json)["payload"].get("team_mode") is True
            self.handoff = recheck(db, chat)
            if bind_plugins:
                from app.services.agent_plugins import bind_versions, versions
                if not versions() and '"agent_plugins"' not in (chat.tool_progress_json or ""):
                    return
                progress = json.loads(chat.tool_progress_json or "{}")
                if bind_versions(progress, resumed=self.claim.version > 1):
                    chat.tool_progress_json = json.dumps(progress)
                    db.commit()

    def charge_review_recovery(self, context):
        from app.services.team_budget import charge_review_recovery

        with self.sessions() as db:
            run = self._lock(db, provider_context=context)
            if not self.team_mode or run.phase != "review" or run.generation_id != context.generation_id:
                raise ChatToolStateUnavailable("审核恢复与当前回答不匹配")
            request = json.loads(run.request_json)["payload"]
            if (request.get("knowledge_base_id") or request.get("knowledge_base_ids")
                    or not charge_review_recovery(run)):
                return False
            db.commit()
            return True

    def review_team_execution(self, run_id, lease_version, generation_id, *, provider_context=None):
        """仅在本次审核的有效租约内读取任务计数和旧核对记录，不向审核模型传递成员指令或资料。"""
        from app.services.agent_team.board import public_board
        from app.services.agent_team.work import review_counts
        from app.services.tools.run_policy import resolve_tool_run_policy

        if (not self.team_mode or run_id != self.claim.run_id or type(lease_version) is not int
                or lease_version != self.claim.version):
            raise ChatToolStateUnavailable("审核上下文与协作运行不匹配")
        with self.sessions() as db:
            run = self._lock(db, provider_context=provider_context)
            if run.generation_id != generation_id:
                raise ChatToolStateUnavailable("审核的回答版本已变化")
            rows = public_board(run)["tasks"]
            progress = json.loads(run.tool_progress_json or "{}")
            history = progress.get("team", {}).get("verify_history", [])
        # 只允许服务端分配的编号及有限状态，不能直接透传公开板上将来可能增加的字段。
        limit = resolve_tool_run_policy("auto").max_total_tool_calls
        members = {f"M{i}" for i in range(1, limit + 1)}
        tasks = []
        for index, row in enumerate(rows, 1):
            counts = {key: row.get(key, 0) for key in
                      ("sent_count", "delivered_count", "unconfirmed_count", "peer_read_count")}
            counts.update({key: row[key] for key in ("pending_verify_count", "recheck_read_count") if key in row})
            if (row.get("id") != f"T{index}" or row.get("member") not in members
                    or row.get("status") not in ("queued", "running", "completed", "failed", "blocked", "cancelled")
                    or type(row.get("attempt")) is not int or row["attempt"] < 1
                    or any(type(n) is not int or n < 0 for n in counts.values())):
                raise ChatToolStateUnavailable("协作任务状态无效")
            tasks.append(dict(id=row["id"], member=row["member"], status=row["status"],
                              attempt=row["attempt"], **counts))
        verified = _review_verify_history(history, rows, limit)
        work = review_counts(run_id, progress, rows, limit)
        return {"tasks": tasks, **({"verify_history": verified} if verified else {}), **({"work": work} if work else {})}

    def _verify_team_checkpoint(self, progress, state, next_node):
        from app.services.agent_team.board import project, unseal, validate_dependencies

        agent = (state or {}).get("agent_state", {})
        keys = {"team", "team_round", "team_receipt"}
        if not keys.intersection(progress) and "team_state" not in agent:
            return
        if not self.team_mode or not state or not keys.issubset(progress):
            raise ChatToolStateUnavailable("协作任务缺少恢复数据，不能重新派发")
        if next_node == "team" and state["round_index"] == progress["team_round"]:
            # 本轮的成员回执先于图节点提交，由调度器按原提案与运行内回执逐项恢复。
            if not agent.get("team_proposal"):
                raise ChatToolStateUnavailable("协作任务缺少原提案")
            return
        # 仅查看状态的轮次不改变任务板版本，不能要求回执轮次等于最新规划轮次。
        if not agent.get("team_state") or progress["team_round"] > state["round_index"]:
            raise ChatToolStateUnavailable("协作任务检查点缺少已派发的任务板")
        board = unseal(self.claim.run_id, agent["team_state"])
        validate_dependencies({row["id"]: row for row in board["tasks"]})
        if not _same_public_state(project(board), progress["team"]):
            raise ChatToolStateUnavailable("协作任务检查点与已保存的进度不一致")

    def validate_state(self, state, context, *, next_node, pending_sources=(), pending_artifacts=()):
        """接管前核对业务事实，模型预算仍以已登记消耗为准。"""
        executor = context.service.executor
        current = context.service.run_policy
        self.policy = current.to_public_dict()
        self.skill = context.skill_context.to_public_dict() if context.skill_context else None
        with self.sessions() as db:
            chat = self._lock(db)
            progress = json.loads(chat.tool_progress_json or "{}")
            self.goal_enabled = context.adaptive and goal_control.supported(chat)
            self.interactive_auto = (self.goal_enabled and chat.execution_mode == "interactive"
                                     and not self.shared_budget and not self.skill)
            if self.team_mode and (not context.adaptive or self.skill
                    or not getattr(executor.action_guard.scope.research_scope, "team_mode", False)):
                raise ChatToolStateUnavailable("自主协作仅允许工作区只读查询")
            if "handoff" in json.loads(chat.request_json):
                from app.services.research_scope import current_scope
                scope = current_scope(db, chat.user_id, chat.project_id, chat.assistant_message_id)
                if (not self.handoff or not scope or not scope.handoff_id or not context.adaptive or self.skill
                        or scope != executor.action_guard.scope.research_scope or context.query != self.handoff.goal):
                    raise ChatToolStateUnavailable("续办只能使用已确认的只读工作区资料")
            self._verify_team_checkpoint(progress, state, next_node)
            from app.services import planning_recovery
            self.pending_retry = planning_recovery.recover(self, db, chat, progress, state, next_node)
            planning_tokens = progress.get("planning_tokens", 0)
            if state is None:
                if (chat.tool_finished_at is not None or progress.get("read_attempts") or progress.get("context_attempts") or progress.get("operations")):
                    raise ChatToolStateUnavailable("工具运行缺少恢复数据，不能重新规划旧任务")
                return planning_tokens, []
            if state.get("checkpoint_schema") != CHECKPOINT_SCHEMA:
                raise ChatToolStateUnavailable("不支持的工具检查点版本")
            budget = state.get("budget")
            if not isinstance(budget, ToolRunBudget) or not isinstance(budget.policy, ToolRunPolicy):
                raise ChatToolStateUnavailable("工具检查点缺少有效预算")
            saved = budget.policy.to_public_dict()
            if (not _same_public_state(state.get("policy"), saved)
                    or "skill" not in state or not _same_public_state(state["skill"], self.skill)
                    or not any(_same_public_state(saved, item) for item in current.compatible_public_policies())):
                raise ChatToolStateUnavailable("工具策略、Skill 或预算已变化，不能继续旧计划")
            if saved != self.policy:
                # 仅本次图使用旧硬限，调用方复用的服务仍按当前策略启动新任务。
                context.service = copy(context.service)
                context.service.run_policy = budget.policy
                self.policy = saved
            executing = next_node in {"execute", "wave"}
            verify = self._evidence_verifier(db, chat, executor)
            sources = self._hydrate_evidence(state["sources"], verify, allow_stale=context.adaptive or next_node == "wait")
            if self.pending_retry and any(source.metadata.get("agent_evidence_stale") for source in sources):
                raise ChatToolStateUnavailable("补试依赖的证据已变化。")
            executor.action_guard.remember_sources(sources)
            control = progress.get("goal_control", {})
            if protected := control.get("protected"):
                executor.action_guard.protect_guidance(protected)
            if (control.get("instruction") and control.get("pending")
                    and state["agent_state"].get("guidance_revision") == control["instruction_revision"]):
                executor.action_guard.protect_guidance([control["instruction"]])
            self._validate_plan(db, executor, state.get("plan"), state.get("tool_snapshots", {}))
            recover_evidence = []
            if executing and time.perf_counter() >= state["budget"].deadline:
                recover_evidence.extend(self._hydrate_evidence(pending_sources, verify, allow_stale=context.adaptive))
                references = dict.fromkeys(pending_artifacts, False)
                references.update((step.artifact_id, False) for step in operations(chat) if step.artifact_id)
                pending = (state.get("wave") or {}).get("pending", {})
                for attempt_key in progress.get("read_attempts", {}):
                    attempt_round, _, call_key = attempt_key.partition(":")
                    call_id, separator, digest = call_key.rpartition(":sha256:")
                    if attempt_round == str(state["round_index"]) and separator and call_id in pending:
                        ref = self._large_read_key(chat.id, state["round_index"], call_id, f"sha256:{digest}")
                        references.setdefault(ref, True)
                for artifact_id, missing_ok in references.items():
                    try:
                        result = verify(artifact_id, missing_ok=missing_ok)
                    except InvocationRuntimeError as exc:
                        if context.adaptive and exc.code in {"artifact_scope_changed", "approval_state_changed"}:
                            continue
                        raise
                    if result and is_usable_tool_result(result[0]):
                        sources = result[0].sources
                        self._link_evidence(artifact_id, sources)
                        recover_evidence.extend(sources)
            return planning_tokens, recover_evidence

    @staticmethod
    def _attempts(db, chat_id):
        chat = db.get(ChatRun, chat_id)
        progress = json.loads(chat.tool_progress_json or "{}")
        read_attempts = sum(progress.get("read_attempts", {}).values()) + progress.get("context_attempts", 0)
        write_attempts = sum(operation.attempts for operation in operations(chat))
        return read_attempts + write_attempts

    def reserve_context_read(self):
        """额外上下文读取和接管重查都在检索前计入同一运行与共享预算。"""
        with self.sessions() as db:
            chat = self._lock(db)
            if (not self.policy or self._attempts(db, chat.id) >= self.policy["max_total_tool_calls"]
                    or self.shared_budget and not self._remaining(chat)["tools"]):
                return False
            progress = json.loads(chat.tool_progress_json or "{}")
            self._charge(db, tools=1, progress=progress)
            progress["context_attempts"] = progress.get("context_attempts", 0) + 1
            chat.tool_progress_json = json.dumps(progress)
            db.commit()
            return True

    def attempts_used(self):
        with self.sessions() as db:
            chat = self._lock(db)
            return self._attempts(db, chat.id)

    @staticmethod
    def _sandbox_completion_source(db, chat, job_id, call_id):
        from app.models.plugin import SandboxJob
        from app.services.sandbox_service import SandboxService

        receipt = {"kind": "sandbox", "id": job_id}
        step = next((step for step in operations(chat) if step.business_receipt == receipt
                     and (call_id is None or step.call_id.partition(":")[2] == call_id)), None)
        job = db.get(SandboxJob, job_id, populate_existing=True) if step else None
        if not job or (job.user_id, job.project_id, job.status) != (chat.user_id, chat.project_id, "succeeded"):
            raise InvocationRuntimeError("artifact_scope_changed", "沙箱完成回执已失效。")
        try:
            SandboxService(db).authorize_result(job)
        except (ValueError, OSError) as exc:
            raise InvocationRuntimeError("artifact_scope_changed", "沙箱结果不可访问。") from exc
        session_hint = f"可继续使用 session_id={job.session_id}。" if job.session_id else ""
        return ExternalSource("sandbox_result", "sandbox", "沙箱步骤已完成",
            f"任务 {job.id} 已完成。调用 sandbox.jobs.get 获取结果。{session_hint}",
            metadata={"job_id": job.id, "status": job.status, "session_id": job.session_id,
                      "tool_key": "sandbox.jobs.get", "call_id": step.call_id.partition(":")[2]})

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
                if state["kind"] == "sandbox" and state["status"] == "succeeded":
                    try:
                        sources.append(self._sandbox_completion_source(db, chat, state["id"], state.get("call_id")))
                    except InvocationRuntimeError:
                        pass
                    continue
                if state["kind"] != "approval" or state["status"] != "consumed":
                    continue
                step = next((item for item in operations(chat) if item.call_id == f"{round_index}:{state['call_id']}"), None)
                if not step:
                    continue
                receipt = step.business_receipt
                if receipt != {"kind": "file_edit", "id": state["id"]}:
                    continue
                call = PlannedToolCall(state["call_id"], step.tool_key, "workspace", "workspace_file", step.tool_key,
                    1, "", arguments=step.resource)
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
            from app.services.chat_handoff import remember_reads
            remember_reads(chat, progress, state, stage, self.skill)
            goal_control.record(ChatRunService(db), chat, progress, state, stage)
            chat.tool_progress_json = json.dumps(progress)
            if stage in {"decided", "observed"}:
                ChatRunService(db).progress(chat, step="确定下一步" if stage == "decided" else "核对工具结果")
            agent = state["agent_state"]
            event = {"type": "tool_agent_progress", "stage": stage, "round": state["round_index"],
                "action": getattr(state["plan"], "agent_action", None), "tool_calls": state["budget"].tool_calls_used,
                "observed_sources": len(state["sources"]), "compactions": agent["compactions"],
                "progress_signal": agent.get("progress_signal", "none"),
                "stagnant_rounds": agent.get("stagnant_rounds", 0),
                "limit_reason": agent.get("progress_limit") or (
                    state["terminal_reason"] if state["terminal_reason"].endswith("_exhausted") else ""),
                **goal_progress(agent.get("goal_steps", []))}
            if reason := agent.get("replan_reason"):
                event["replan_reason"] = reason
            ChatRunService(db)._event(chat, event)
            db.commit()

    def _verify_planning_scope(self, db, chat, disclosures, team_locators, file_scope):
        from app.services.tools.catalog import ToolCatalog
        self._verify_skill(db, chat)
        if disclosures or team_locators:
            catalog = ToolCatalog(db=db, user_id=chat.user_id, project_id=chat.project_id)
            if team_locators:
                from app.services.agent_team.access import verify_locators
                try:
                    verify_locators(db, chat, catalog, team_locators, file_scope)
                except InvocationRuntimeError as exc:
                    raise ChatToolStateUnavailable("协作资料或读取权限已变化") from exc
            for expected in disclosures:
                current = catalog.get_or_none(expected.tool_key)
                if (not current or not current.enabled_by_default or not catalog.visible_for_planning(current.tool_key)
                        or tool_execution_snapshot(current) != tool_execution_snapshot(expected)
                        or current.description != expected.description):
                    raise ChatToolStateUnavailable("工具目录或权限已变化，请重新发起任务。")

    def check_planning_retry(self, round_index, total, *, disclosures, team_locators=(), file_scope=None,
                             request=None, sources=(), executor=None):
        """退避期间不持有事务。发出请求前重查租约、取消、目录与本轮已扣额度。"""
        with self.sessions() as db:
            chat = self._lock(db)
            self._verify_planning_scope(db, chat, disclosures, team_locators, file_scope)
            state = json.loads(chat.tool_progress_json or "{}")
            from app.services import planning_recovery
            if sources:
                try:
                    self._hydrate_evidence(sources, self._evidence_verifier(db, chat, executor), allow_stale=False)
                except InvocationRuntimeError as exc:
                    raise ChatToolStateUnavailable("补试依赖的证据已变化。") from exc
            planning_recovery.start(self, db, chat, state, round_index, total, disclosures, request)
            # 证据核验可能跨过租约或任务期限。条件更新也防止 SQLite 并发领取同一回执。
            from sqlalchemy import update
            now = utcnow()
            result = db.execute(update(ChatRun).where(
                ChatRun.id == chat.id, ChatRun.status == "running", ChatRun.lease_owner == self.claim.owner,
                ChatRun.lease_version == self.claim.version, ChatRun.lease_expires_at > now,
                ChatRun.deadline_at > now, ChatRun.tool_progress_json == chat.tool_progress_json,
            ).values(tool_progress_json=json.dumps(state)).execution_options(synchronize_session=False))
            if result.rowcount != 1:
                raise ChatLeaseLost()
            db.commit()

    def reserve_planning_tokens(self, tokens, maximum, *, disclosures=(), round_index=None, repair_reason=None,
                                continuation=None, team_locators=(), file_scope=None, busy_delay=None,
                                request=None, wall_ms=None):
        with self.sessions() as db:
            chat = self._lock(db)
            self._verify_planning_scope(db, chat, disclosures, team_locators, file_scope)
            state = json.loads(chat.tool_progress_json or "{}")
            repair = state.get("plan_repair", {})
            repairing = round_index is not None and repair.get("round") == round_index
            retried = round_index is not None and state.get("planning_busy_round") == round_index
            # 只有仍持有上一次响应的执行流能衔接本轮纠正或补试。接管不会继承 continuation。
            if continuation is not None and state.get("planning_tokens") != continuation:
                raise ChatToolStateUnavailable("规划请求额度已变化，无法安全继续。")
            busy_retry = busy_delay is not None
            if busy_retry and (round_index is None or continuation is None or retried or not 0 <= busy_delay <= 10):
                raise ChatToolStateUnavailable("本轮规划无法重复补试。")
            if repairing and (continuation is None or repair.get("status") != "scheduled"
                              or repair.get("reason") != repair_reason):
                raise ChatToolStateUnavailable("规划纠正状态已变化，无法安全继续。")
            if retried and (continuation is None or not repair_reason or state.get("planning_busy_pending")):
                raise ChatToolStateUnavailable("本轮规划已预留补试，无法安全重复提交。")
            if continuation is not None and not (busy_retry or repairing or retried):
                raise ChatToolStateUnavailable("缺少本轮规划续接记录。")
            total = state.get("planning_tokens", 0) + tokens
            if total > maximum:
                return None
            if self.shared_budget and not self._remaining(chat)["requests"]:
                from app.services.tools.agent_planning import AgentPlanningBudgetExhausted
                raise AgentPlanningBudgetExhausted("shared_budget_exhausted")
            if self.team_mode and tokens > self._remaining(chat)["planning_tokens"]:
                return None
            self._charge(db, requests=1, tokens=tokens, progress=state)
            state["planning_tokens"] = total
            if busy_retry:
                state["planning_busy_round"] = round_index
                state["planning_busy_pending"] = self.claim.version
                from app.services import planning_recovery
                planning_recovery.schedule(self, db, chat, state, round_index, busy_delay, tokens, maximum,
                                           disclosures, request, wall_ms)
                ChatRunService(db)._event(chat, {"type": "provider_retry", "stage": "planning",
                    "round": round_index, "reason": "provider_busy", "delay_seconds": busy_delay})
            if repair_reason and not repairing:
                state["plan_repair"] = dict(round=round_index, reason=repair_reason, status="scheduled")
                ChatRunService(db)._event(chat, {"type": "tool_agent_plan_repair", **state["plan_repair"]})
            chat.tool_progress_json = json.dumps(state)
            db.commit()
            return total

    def finish_plan_repair(self, round_index, status):
        with self.sessions() as db:
            chat = self._lock(db)
            state = json.loads(chat.tool_progress_json or "{}")
            repair = state.get("plan_repair", {})
            if repair.get("round") != round_index or repair.get("status") != "scheduled":
                return
            repair["status"] = status
            chat.tool_progress_json = json.dumps(state)
            ChatRunService(db)._event(chat, {"type": "tool_agent_plan_repair", **repair})
            db.commit()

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
        if self.skill and not entries:
            with self.sessions() as db:
                self._verify_skill(db, self._lock(db))
        try:
            self.hydrate_evidence([entries], executor)
        except InvocationRuntimeError as exc:
            raise ChatToolStateUnavailable(str(exc)) from exc

    def _evidence_verifier(self, db, chat, executor, *, defer_approval=False):
        from app.services.tools.catalog import ToolCatalog

        self._verify_skill(db, chat)
        catalog = ToolCatalog(db=db, user_id=chat.user_id, project_id=chat.project_id)
        verified = {}

        def verify(artifact_id, *, source=None, expected_call=None, round_index=None, missing_ok=False):
            if artifact_id is not None and artifact_id in verified:
                return verified[artifact_id]
            artifact = AgentArtifactStore(db).get(chat.user_id, artifact_id, project_id=chat.project_id or "global") if artifact_id is not None else None
            if missing_ok and artifact is None:
                return None
            if source is not None:
                if source._checkpoint_access is not None:
                    self._verify_native_read(db, chat, executor, catalog, source)
                    return source
                if source.source_type == "sandbox_result" and source.provider == "sandbox":
                    return self._sandbox_completion_source(db, chat, source.metadata.get("job_id"), source.metadata.get("call_id"))
                if source.source_type != "workspace_file_revision" or source.provider != "workspace":
                    raise ChatToolStateUnavailable("工具证据缺少可复核的业务回执")
                candidates = (item for item in operations(chat) if item.tool_key == source.metadata.get("tool_key"))
                step = next((item for item in candidates if item.call_id.partition(":")[2] == source.metadata.get("call_id")), None)
            elif artifact and artifact.artifact_type == "chat_large_read":
                result = self._verify_large_read(db, chat, executor, catalog, artifact,
                    expected_call=expected_call, round_index=round_index)
                verified[artifact_id] = result
                return result
            else:
                step = find_operation(chat, artifact.step_id) if artifact else None
            if not step or step.chat_run_id != chat.id:
                raise ChatToolStateUnavailable("工具证据不属于当前运行")
            if expected_call and (step.call_id != f"{round_index}:{expected_call.call_id}" or step.tool_key != expected_call.tool_key):
                raise ChatToolStateUnavailable("工具任务引用的业务产物与调用不匹配")
            call = expected_call or PlannedToolCall(step.call_id.partition(":")[2], step.tool_key, "", "", step.tool_key,
                1, "", arguments=step.resource)
            definition = catalog.get_or_none(step.tool_key)
            if self.skill and step.tool_key not in self.skill["allowed_tool_keys"]:
                raise ChatToolStateUnavailable("工具已不在当前 Skill 权限内")
            if source is not None:
                receipt = step.business_receipt
                restored = restore_business_receipt(db, chat, call, receipt)
                if (not restored or restored[0].status != "success"
                        or restored[0].sources[0].metadata.get("revision_id") != source.metadata.get("revision_id")):
                    raise ChatToolStateUnavailable("文件写入回执已变化")
                self._validate_sources(db, chat, restored[0].sources, check_revision=True)
                self._verify_call_access(db, executor, definition, call, {"tool_snapshot": step.tool_snapshot})
                return restored[0].sources[0]
            if step.artifact_id != artifact_id or artifact.artifact_type != "chat_tool_result":
                raise ChatToolStateUnavailable("工具检查点引用的已提交产物不可用")
            try:
                ToolInvocationRuntime.validate_artifact(chat, step, artifact)
                ToolInvocationRuntime.verify_artifact_content(artifact)
                stored = codec.loads(artifact.content_json)
                call = expected_call or stored[0].call
                result = ToolInvocationRuntime.resolve_verified_artifact(db, chat, step, artifact,
                    executor=executor, definition=definition, call=call, snapshot=step.tool_snapshot,
                    decode=lambda _: stored, sources=lambda result: (item for item in result[0].sources if
                        not (defer_approval and result[0].status in {"confirmation_required", "execution_pending"})),
                    verify_access=lambda result: bool(result[0].sources) or result[0].status in {"success", "confirmation_required", "execution_pending"})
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

    def _verify_native_read(self, db, chat, executor, catalog, source):
        self._verify_read_access(db, chat, executor, catalog, source._checkpoint_access, sources=[source])

    def _verify_read_access(self, db, chat, executor, catalog, access, *, sources):
        call = access["call"]
        definition = catalog.get_or_none(call.tool_key)
        if (access["run_id"] != chat.id or not definition or (self.skill and call.tool_key not in self.skill["allowed_tool_keys"])
                or not InvocationRecoveryPolicy.for_tool(definition).allows_unknown_result_retry):
            raise InvocationRuntimeError("artifact_permission_changed", "工具证据的当前权限或范围已变化。")
        self._validate_sources(db, chat, sources, check_revision=True)
        if access.get("link_sources"):
            from app.services.research_scope import SEARCH, safe_link
            for url, proof in access["link_sources"].items():
                if (proof["run_id"] != chat.id or proof["call"].tool_key not in SEARCH or not safe_link(url)
                        or proof.get("link_sources")):
                    raise ChatToolStateUnavailable("公开文档的搜索来源无效")
                self._verify_read_access(db, chat, executor, catalog, proof, sources=[])
                executor.action_guard.public_urls[url] = proof
        self._verify_call_access(db, executor, definition, call, {"tool_snapshot": access["snapshot"]})
        if definition.precondition.get("kind") == "local_guard":
            ToolInvocationRuntime.verify_guard(catalog, definition, call)
        elif definition.precondition:
            from app.services.tools.credentials import ToolCredentialResolver
            try:
                current = current_revision_hash(db, executor, ToolCredentialResolver(db), catalog, call, definition.precondition)
            except PermissionError:
                raise InvocationRuntimeError("artifact_permission_changed", "读取前置条件的当前权限已变化。") from None
            if not current:
                raise InvocationRuntimeError("artifact_scope_changed", "读取前置条件引用的版本已变化。")

    def reuse_native_file_read(self, executor, call, sources):
        from app.services.tools.workflow import ToolWorkflowService

        if call.tool_key != "workspace.files.read" or call.arguments.get("refresh") is True:
            return None
        signature = ToolWorkflowService.call_fingerprint_for(call)
        for source in reversed(sources):
            access = source._checkpoint_access
            if (not access or not source.used_in_prompt or source.metadata.get("quality_status") != "valid"
                    or source.metadata.get("empty_reason") or access["fingerprint"] != signature):
                continue
            try:
                current, = self.hydrate_evidence([[source]], executor)[0]
            except InvocationRuntimeError as exc:
                if exc.code != "artifact_scope_changed":
                    raise
                continue
            current = replace(current, citation_label=None, metadata={**current.metadata, "call_id": call.call_id})
            event = ToolTraceEvent("tool_result_reused", {"call_id": call.call_id, "tool_key": call.tool_key,
                "chat_run_id": self.claim.run_id, "reuse_kind": "read_within_run"})
            return ToolCallResult(call, "success", [current], 0, quality_status="valid"), [event]
        return None

    def _first_file_lookup(self, executor, call, counts, fingerprint, prior_sources):
        scope = getattr(executor.action_guard.scope, "research_scope", None) or executor.research_scope
        if (call.tool_key != READ or not self.policy or self.policy["mode"] != "auto"
                or self.claim.version != 1 or self.shared_budget or self.skill or self.handoff or self.pending_retry
                or scope and (scope.task_id or scope.team_mode or scope.handoff_id)
                or prior_sources or call.result_bindings or set(call.arguments) != {"file_id"}):
            return False
        return not any(key.endswith(":" + fingerprint) for key in counts)

    def _prepare_native_read(self, executor, call, round_index, expected, prior_sources=()):
        from app.services.tools.catalog import ToolCatalog
        from app.services.tools.workflow import ToolWorkflowService

        with self.sessions() as db:
            chat = self._lock(db)
            catalog = ToolCatalog(db=db, user_id=chat.user_id, project_id=chat.project_id)
            current = catalog.get_or_none(call.tool_key)
            if not current or not InvocationRecoveryPolicy.for_tool(current).allows_unknown_result_retry:
                raise ChatToolStateUnavailable("工具定义或执行权限已变化。")
            snapshot = tool_execution_snapshot(expected)
            self._verify_skill(db, chat)
            if self.skill and call.tool_key not in self.skill["allowed_tool_keys"]:
                raise ChatToolStateUnavailable("工具已不在当前 Skill 权限内。")
            progress = json.loads(chat.tool_progress_json or "{}")
            counts = progress.setdefault("read_attempts", {})
            fingerprint = ToolWorkflowService.call_fingerprint_for(call)
            try:
                self._verify_call_access(db, executor, current, call, {"tool_snapshot": snapshot})
            except _FileUnavailable:
                # 仅普通 Auto 首次定位允许换路径。已记账、复用、接管均保持原拒绝。
                if not self._first_file_lookup(executor, call, counts, fingerprint, prior_sources):
                    raise
                ToolInvocationRuntime.validate_arguments(current, call.arguments)
                return "unavailable", None
            key = f"{round_index}:{call.call_id}:{fingerprint}"
            attempts = counts.get(key, 0)
            public_call = replace(call, arguments=call.public_arguments(), _argument_ref=None)
            access = {"run_id": chat.id, "call": public_call, "snapshot": snapshot, "fingerprint": fingerprint}
            if call.tool_key in {"web.exa.fetch", "web.public.document"}:
                links = call.arguments.get("urls", [call.arguments.get("url")])
                access["link_sources"] = {url: executor.action_guard.public_urls[url] for url in links
                                          if url in executor.action_guard.public_urls}
            if attempts:
                # Store 可能先于原生 Task 确认提交。先对账，再计入新的实际请求。
                artifact_id = self._large_read_key(chat.id, round_index, call.call_id, fingerprint)
                artifact = AgentArtifactStore(db).get(chat.user_id, artifact_id, project_id=chat.project_id or "global")
                if artifact is not None:
                    result, _ = self._decode_large_read(chat, artifact, expected_call=call, round_index=round_index)
                    # 消费回执时仍会复核当前资源版本。无论结果有效与否，都不重复发送同一请求。
                    return "reuse", self._large_read_receipt(artifact_id, result[0])
            if (attempts >= 3 or self.shared_budget and not self._remaining(chat)["tools"]
                    or self.policy and self._attempts(db, chat.id) >= self.policy["max_total_tool_calls"]):
                return "skip", access
            self._charge(db, tools=1, progress=progress)
            counts[key] = attempts + 1
            chat.tool_progress_json = json.dumps(progress)
            db.commit()
            return "execute", access

    async def _native_read(self, execute, call, expected, round_index, prior_sources):
        from app.services.tools.db_boundary import release_read_transaction

        executor = execute.__self__
        release_read_transaction(executor.db)
        scope = executor.action_guard.scope
        research = getattr(scope, "research_scope", None)
        if research and not research.arguments_ok(call.tool_key, call.arguments, executor.action_guard.public_urls):
            response, events = executor._skipped(call, "该操作超出已选资料或公开主题范围。")
            return {"response": response, "events": events}
        if prior_sources:
            reused = await asyncio.to_thread(self.reuse_native_file_read, executor, call, prior_sources)
            if reused is not None:
                response, events = reused
                source_access = response.sources[0]._checkpoint_access
                access = {**source_access, "call": replace(call, arguments=call.public_arguments(), _argument_ref=None)}
                return await self._native_reply(round_index, response, events, access)
        async with self.write_lock:
            action, access = await asyncio.to_thread(self._prepare_native_read, executor, call, round_index, expected, prior_sources)
        if action == "unavailable":
            reason = "未执行。请核对文件标识或在授权范围内重新定位。"
            response = ToolCallResult(call, "error", [], 0, error_message=reason, retryable=False)
            event = ToolTraceEvent("tool_policy_check", {"call_id": call.call_id, "tool_key": call.tool_key,
                                                       "status": "denied", "reason": reason})
            return {"response": response, "events": [event]}
        if action == "reuse":
            return {**access, "reused": True}
        if action == "skip":
            response, events = executor._skipped(call, "该任务实际工具请求已达到重试或总预算。")
        else:
            response, events = await agent_plugins.execute_tool(lambda: executor._execute(call), round_index)
            for source in response.sources:
                source._checkpoint_access = access
                source.metadata.setdefault("quality_status", response.quality_status)
        return await self._native_reply(round_index, response, events, access)

    async def _native_reply(self, round_index, response, events, access):
        result = codec.sanitize((response, events))
        payload = json.dumps(codec.encode({"round": round_index, "access": codec.sanitize({**access, "projection_skill": self.skill}), "result": result}),
            ensure_ascii=False, allow_nan=False)
        if len(payload.encode()) <= INLINE_READ_BYTES:
            return {"response": result[0], "events": result[1]}
        key = self._large_read_key(access["run_id"], round_index, response.call.call_id, access["fingerprint"])
        async with self.write_lock:
            await asyncio.to_thread(self._store_large_read, key, payload)
        return self._large_read_receipt(key, response)

    @staticmethod
    def _large_read_receipt(artifact_id, response):
        return {"artifact_id": artifact_id, "events": [], "large_read": {
            "call_id": response.call.call_id, "tool_key": response.call.tool_key,
            "status": InvocationOutcome.from_result(response).step_status}}

    @staticmethod
    def _large_read_key(run_id, round_index, call_id, fingerprint):
        return str(uuid5(NAMESPACE_URL, f"chat-large-read:{run_id}:{round_index}:{call_id}:{fingerprint}"))

    def _store_large_read(self, key, payload):
        with self.sessions() as db:
            chat = self._lock(db)
            store = AgentArtifactStore(db)
            existing = store.get(chat.user_id, key, project_id=chat.project_id or "global")
            if existing is None:
                store.create(run=chat, step=SimpleNamespace(id=key, chat_run_id=chat.id), key=key,
                    artifact_type="chat_large_read", content_json=payload)
                db.commit()
            else:
                self._decode_large_read(chat, existing)

    @classmethod
    def _decode_large_read(cls, chat, artifact, *, expected_call=None, round_index=None):
        from app.services.tools.workflow import ToolWorkflowService

        if (artifact.chat_run_id, artifact.user_id, artifact.project_id, artifact.artifact_type) != (
                chat.id, chat.user_id, chat.project_id, "chat_large_read") or artifact.step_id != artifact.id:
            raise ChatToolStateUnavailable("大结果引用不属于当前工具运行。")
        ToolInvocationRuntime.verify_artifact_content(artifact)
        stored = codec.loads(artifact.content_json)
        result = stored["result"]
        response = result[0]
        access = stored.get("access")
        if access is None and response.sources:
            # 旧 Store 结果将身份保存在来源上。
            access = response.sources[0]._checkpoint_access
        if (not access or access["run_id"] != chat.id or access["call"].tool_key != response.call.tool_key
                or any(not source._checkpoint_access or source._checkpoint_access["fingerprint"] != access["fingerprint"]
                       or source._checkpoint_access["run_id"] != chat.id for source in response.sources)):
            raise ChatToolStateUnavailable("大结果引用缺少有效的调用身份。")
        signature = access["fingerprint"]
        expected_key = cls._large_read_key(chat.id, stored["round"], response.call.call_id, signature)
        if artifact.id != expected_key or (expected_call and (round_index != stored["round"]
                or (expected_call.call_id, expected_call.tool_key) != (response.call.call_id, response.call.tool_key)
                or ToolWorkflowService.call_fingerprint_for(expected_call) != signature)):
            raise ChatToolStateUnavailable("大结果引用与工具调用或参数不匹配。")
        return result, access

    @classmethod
    def read_public_body(cls, db, chat, artifact):
        """仅复核历史读取来源，不获取执行租约，不允许再次执行。"""
        from app.services.artifact_projection import projected_body
        from app.services.tools.catalog import ToolCatalog
        from app.services.tools.executor import ToolExecutor

        result, access = cls._decode_large_read(chat, artifact)
        if "projection_skill" not in access:
            return None  # 旧快照没有当时的技能边界，只可由原运行恢复。
        body = projected_body(result[0])
        if not body:
            return None
        verifier = cls(None, None)
        verifier.skill = access["projection_skill"]
        verifier._verify_skill(db, chat)
        catalog = ToolCatalog(db=db, user_id=chat.user_id, project_id=chat.project_id)
        message = db.get(Message, chat.user_message_id, populate_existing=True)
        if not message or message.conversation_id != chat.conversation_id or message.role != "user":
            return None
        executor = ToolExecutor(db=db, catalog=catalog, user_id=chat.user_id, project_id=chat.project_id,
                                original_task=message.content, assistant_message_id=chat.assistant_message_id)
        from app.services.research_scope import current_scope
        executor.research_scope = current_scope(db, chat.user_id, chat.project_id, chat.assistant_message_id)
        if not executor.research_scope or executor.research_scope.run_id != chat.id:
            return None
        executor.action_guard.scope = replace(executor.action_guard.scope, research_scope=executor.research_scope)
        verifier._verify_read_access(db, chat, executor, catalog, access, sources=result[0].sources)
        return body

    def _verify_large_read(self, db, chat, executor, catalog, artifact, **identity):
        result, access = self._decode_large_read(chat, artifact, **identity)
        self._verify_read_access(db, chat, executor, catalog, access, sources=result[0].sources)
        if "projection_skill" in access and chat.project_id:
            from app.services.artifact_projection import projected_body, redact_body
            content = projected_body(result[0])
            if content:
                for source in result[0].sources:
                    source.display_text = redact_body(source.display_text)
                    if len(source.display_text.strip()) > 1200:
                        source.metadata.update(evidence_pretruncated=True, coverage_complete=False)
                    source.metadata["read_reference"] = artifact.id
                    source.metadata["read_chars"] = len(content)
        return result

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

        if definition is None:
            raise ChatToolStateUnavailable("当前权限、凭据或资源范围已变化")
        ToolInvocationRuntime.verify_snapshot(definition, saved.get("tool_snapshot"))
        denial = ToolInvocationRuntime.access_denial(db, executor, ToolCredentialResolver(db), definition, call)
        if denial:
            error = _FileUnavailable if denial == "file_unavailable" else ChatToolStateUnavailable
            raise error("当前权限、凭据或资源范围已变化")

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
                    current = verify(None, source=entry)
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

    def hydrate_events(self, events, executor, *, allow_stale=False):
        if all(isinstance(event, ToolTraceEvent) for event in events):
            return events
        from app.services.tools.catalog import ToolCatalog

        with self.sessions() as db:
            chat = self._lock(db)
            catalog = ToolCatalog(db=db, user_id=chat.user_id, project_id=chat.project_id)
            result, artifacts = [], {}
            for entry in events:
                if isinstance(entry, ToolTraceEvent):
                    result.append(entry)
                    continue
                artifact_id, index = entry["event_ref"]
                if artifact_id not in artifacts:
                    try:
                        artifacts[artifact_id] = self._load_artifact(db, chat, artifact_id, executor, catalog)
                    except InvocationRuntimeError as exc:
                        if not allow_stale or exc.code != "artifact_scope_changed":
                            raise
                        artifacts[artifact_id] = None
                loaded = artifacts[artifact_id]
                if loaded is None:
                    continue
                _, stored = loaded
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
            goal_control.close(ChatRunService(db), chat)
            self.clear_protected_arguments(chat)
            for operation in operations(chat):
                if operation.status == "running":
                    operation.status = "blocked"
                    save_operation(operation)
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

    async def checkpoint_reply(self, execute, call, *, expected, round_index, prior_sources=()):
        """普通读取直接返回原生 Task 结果，副作用仍使用业务回执。"""
        definition = expected.catalog.get_or_none(call.tool_key)
        if definition and InvocationRecoveryPolicy.for_tool(definition).allows_unknown_result_retry:
            if definition.adapter_type == "sandbox":
                execute.__self__.adapter_runner.sandbox_provider.run_id = self.claim.run_id
            return await self._native_read(execute, call, definition, round_index, prior_sources)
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

    def _load_artifact(self, db, chat, artifact_id, executor, catalog):
        artifact = AgentArtifactStore(db).get(chat.user_id, artifact_id, project_id=chat.project_id or "global")
        if artifact and artifact.artifact_type == "chat_large_read":
            self._verify_skill(db, chat)
            return self._verify_large_read(db, chat, executor, catalog, artifact)
        step = find_operation(chat, artifact.step_id) if artifact and artifact.step_id else None
        if not step or step.artifact_id != artifact.id:
            raise ChatToolStateUnavailable("工具检查点引用的已提交产物不可用")
        self._verify_result_artifact(chat, step, artifact)
        return codec.loads(artifact.content_json)

    def read_checkpoint_reply(self, executor, call, reply, round_index):
        """读取已提交结果并复核当前授权；这里没有执行器或外部调用。"""
        with self.sessions() as db:
            chat = self._lock(db)
            events = reply["events"]
            if "artifact_id" not in reply:
                response = reply["response"]
                verify = self._evidence_verifier(db, chat, executor)
                try:
                    if any(source._checkpoint_access is None for source in response.sources):
                        raise ChatToolStateUnavailable("工具响应缺少可复核的调用信息")
                    response.sources = self._hydrate_evidence(response.sources, verify, allow_stale=False)
                except InvocationRuntimeError as exc:
                    if self.policy and self.policy["mode"] == "auto" and exc.code == "artifact_scope_changed":
                        return executor._skipped(call, "旧结果引用的资料版本已改变，请重新读取当前资料。")
                    raise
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
            result = await agent_plugins.execute_tool(lambda: execute(call), _task_round.get())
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
        step = find_operation(chat, step_id)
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
            step = next((item for item in operations(chat) if item.call_id == key), None)
            # 回执指纹绑定实际执行参数。
            signature = ToolWorkflowService.call_fingerprint_for(call).split(":", 1)[1]
            if step:
                if (step.tool_key != call.tool_key or ((step.attempts or step.artifact_id) and step.arguments_hash != signature)
                        or step.tool_snapshot != tool_execution_snapshot(definition)):
                    return "blocked", "工具或参数与已保存步骤不一致。"
                if not self._reuse_allowed(db, executor, resolver, definition, call):
                    return "blocked", "当前权限、文件范围或凭据不再允许复用该结果。"
                artifact = AgentArtifactStore(db).get(chat.user_id, step.artifact_id, project_id=chat.project_id or "global") if step.artifact_id else None
                if step.business_receipt:
                    if artifact is not None:
                        ToolInvocationRuntime.validate_artifact(chat, step, artifact)
                        ToolInvocationRuntime.verify_artifact_content(artifact)
                    restored = restore_business_receipt(db, chat, call, step.business_receipt)
                    if not restored:
                        return "blocked", "已有业务动作的结果需要核实。"
                    if not artifact:
                        artifact_id = self._store_result(db, chat, step, restored)
                        db.commit()
                    else:
                        artifact_id = artifact.id
                    return "reused", restored, "business_receipt", artifact_id
                decision = ToolInvocationRuntime.reconcile(chat, step, definition, artifact=artifact,
                    artifact_expected=bool(step.artifact_id), active_owner=self.claim.owner, active_version=self.claim.version)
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
                if sum(1 for _ in operations(chat)) >= MAX_INVOCATIONS:
                    return "blocked", "持久化写操作已达到上限。"
                step = WriteFence(chat, str(uuid4()), key, call.tool_key, signature, tool_execution_snapshot(definition),
                    resource=target_arguments(call.public_arguments()), replacement=replacement_fingerprint(call))
            if not definition.read_only and not step.attempts:
                blocked, restored, receipt = self._prior_business_action(db, chat, step, definition, call, signature)
                if restored:
                    step.business_receipt = receipt
                    artifact_id = self._store_result(db, chat, step, restored)
                    db.commit()
                    return "reused", restored, "business_receipt", artifact_id
                if blocked:
                    return "blocked", "相同业务动作已发起或目标仍待核实，请查看原回执。"
            if (self.shared_budget and not self._remaining(chat)["tools"]
                    or self.policy and self._attempts(db, chat.id) >= self.policy["max_total_tool_calls"]):
                return "blocked", "该任务实际工具请求已达到总预算，不再发起新的调用。"
            step.arguments_hash = signature
            try:
                ToolInvocationRuntime.start_attempt(chat, step, owner=self.claim.owner,
                    lease_version=self.claim.version, lease_expires_at=chat.lease_expires_at)
            except InvocationRuntimeError as exc:
                return "blocked", str(exc)
            self._charge(db, tools=1)
            step_id = step.id
            save_operation(step)
            db.commit()
            return "execute", step_id

    @staticmethod
    def _prior_business_action(db, chat, step, definition, call, signature):
        # 同一文件替换意图换了基线版本也不能创建第二次副作用。
        target = call.arguments.get("file_id")
        for prior in operations(chat):
            if prior.tool_key != call.tool_key or prior.id == step.id or not prior.attempts:
                continue
            same = prior.arguments_hash == signature or (step.replacement and prior.replacement == step.replacement)
            if not same:
                if target and prior.resource.get("file_id") == target and prior.status in {"running", "waiting_approval"}:
                    return True, None, None
                continue
            if prior.tool_snapshot != tool_execution_snapshot(definition):
                return True, None, None
            # 仅略过已结算、未进入审批服务的缺证据步骤。其他同意图的栅栏仍须逐个核对。
            if (prior.tool_key == EDIT and prior.status == "precondition_unmet"
                    and prior.artifact_id and prior.business_receipt is None):
                continue
            receipt = prior.business_receipt
            return True, restore_business_receipt(db, chat, call, receipt), receipt
        return False, None, None

    _reuse_allowed = staticmethod(ToolInvocationRuntime.reuse_allowed)

    _validate_sources = staticmethod(ToolInvocationRuntime.validate_sources)

    def _complete_call(self, step_id, result):
        with self.sessions() as db:
            chat = self._lock(db)
            step = find_operation(chat, step_id)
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
        step.status = InvocationOutcome.from_result(result[0]).step_status
        if (step.tool_key == EDIT and step.business_receipt is None and result[0].status == "skipped"
                and result[0].result_semantics == "precondition_unmet" and not result[0].sources
                and not any(event.type == "tool_call_start" for event in result[1])):
            step.status = "precondition_unmet"
        step.artifact_id = artifact.id
        save_operation(step)
        return artifact.id


def invocation_snapshot(db, chat):
    from app.services.agent_graph.agent_graph import checkpoint_snapshot

    rows = {item.call_id.partition(":")[2]: {"id": item.id, "tool_key": item.tool_key,
        "status": item.status, "attempts": item.attempts} for item in operations(chat)}
    checkpoint = checkpoint_snapshot(db, f"chat-run:{chat.id}")
    if checkpoint is None:
        return list(rows.values())
    from app.services.agent_graph import checkpoint_layout
    state = checkpoint_layout.channels(checkpoint)
    counts = {}
    for key, count in json.loads(chat.tool_progress_json or "{}").get("read_attempts", {}).items():
        call_id = key.partition(":")[2].rsplit(":sha256:", 1)[0]
        counts[call_id] = counts.get(call_id, 0) + count

    def add_read(call_id, tool_key, status):
        if call_id and tool_key and call_id not in rows:
            rows[call_id] = {"id": str(uuid5(NAMESPACE_URL, f"chat-run:{chat.id}:{call_id}")), "tool_key": tool_key,
                "status": status, "attempts": counts.get(call_id, 0)}

    events = list(state.get("events", ()))
    if wave := state.get("wave"):
        events.extend(wave["result"].events)
    for event in events:
        if isinstance(event, ToolTraceEvent) and event.type == "tool_workflow_step_outcome":
            add_read(event.payload.get("call_id"), event.payload.get("tool_key"),
                     event.payload.get("execution_status") or "skipped")
    # 并行节点尚未完成时，已持久化的 Task 仍可投影状态。
    for reply in checkpoint_layout.task_returns(checkpoint):
        if isinstance(response := reply.get("response"), ToolCallResult):
            add_read(response.call.call_id, response.call.tool_key, InvocationOutcome.from_result(response).step_status)
        elif large_read := reply.get("large_read"):
            add_read(large_read["call_id"], large_read["tool_key"], large_read["status"])
    return list(rows.values())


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
    for operation in operations(chat):
        if operation.status in {"planned", "running", "pending"}:
            operation.status = "cancelled" if status == "cancelled" else "failed"
            save_operation(operation)
